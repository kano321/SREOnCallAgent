"""Resolve Alertmanager and fixture data into a strict query context."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from src.datasources.config import DataSourceSettings, render_template
from src.datasources.contracts import ensure_utc, utc_now


class IncidentContextError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(errors))


SENSITIVE_LABEL_KEYS = {
    "authorization",
    "cookie",
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
}


def parse_timestamp(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return ensure_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return ensure_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() == "unknown":
        return None
    return text


def _context_values(incident: Dict[str, Any]) -> Dict[str, Any]:
    alert = incident.get("alert") or {}
    labels = incident.get("labels") or {}
    alertmanager = incident.get("alertmanager") or {}
    return {
        "alert": alert,
        "labels": labels,
        "alertmanager": alertmanager,
        "service": _clean(incident.get("service") or labels.get("service")),
        "environment": _clean(
            incident.get("environment")
            or labels.get("environment")
            or labels.get("env")
        ),
        "cluster": _clean(
            incident.get("cluster")
            or labels.get("cluster")
            or labels.get("cluster_name")
        ),
        "namespace": _clean(
            incident.get("namespace")
            or labels.get("namespace")
            or labels.get("kubernetes_namespace")
        ),
        "metric": _clean(alert.get("metric") or labels.get("metric")),
        "alertname": _clean(
            incident.get("alertname")
            or labels.get("alertname")
            or alert.get("alertname")
        ),
        "timestamp": parse_timestamp(
            alert.get("timestamp") or alertmanager.get("starts_at")
        ),
        "trace_id": _clean(incident.get("trace_id")),
    }


def resolve_incident_context(
    incident: Dict[str, Any],
    settings: DataSourceSettings,
    *,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve mapped defaults and reject missing production context."""
    mode = (mode or settings.mode).lower()
    values = _context_values(incident)
    service_mapping = settings.services.get(values["service"] or "")
    alert_mapping = settings.alerts.get(values["alertname"] or "")

    if service_mapping:
        values["environment"] = values["environment"] or service_mapping.environment
        values["cluster"] = values["cluster"] or service_mapping.cluster
        values["namespace"] = values["namespace"] or service_mapping.namespace
    if alert_mapping and not values["metric"]:
        values["metric"] = _clean(alert_mapping.metric)

    errors = []
    if not values["service"]:
        errors.append("service is required")
    if not values["environment"]:
        errors.append("environment is required")
    if not values["metric"]:
        errors.append("metric is required")
    if not values["timestamp"]:
        if mode == "live":
            errors.append("alert startsAt is required")
        else:
            values["timestamp"] = utc_now()

    if mode == "live" and not service_mapping:
        errors.append(f"service '{values['service']}' is not mapped")

    if errors:
        raise IncidentContextError(errors)

    values["trace_id"] = values["trace_id"] or (
        f"trace-{uuid.uuid4().hex[:16]}"
    )
    values["service_mapping"] = service_mapping
    values["alert_mapping"] = alert_mapping
    values["mode"] = mode
    labels = {
        **incident.get("labels", {}),
        "service": values["service"],
        "environment": values["environment"],
        "metric": values["metric"],
    }
    values["labels"] = {
        key: (
            "[REDACTED]"
            if str(key).strip().lower() in SENSITIVE_LABEL_KEYS
            else value
        )
        for key, value in labels.items()
    }
    if values["cluster"]:
        values["labels"]["cluster"] = values["cluster"]
    return values


def apply_context_to_incident(
    incident: Dict[str, Any],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    resolved = dict(incident)
    resolved["service"] = context["service"]
    resolved["environment"] = context["environment"]
    resolved["cluster"] = context.get("cluster")
    resolved["namespace"] = context.get("namespace")
    resolved["alertname"] = context.get("alertname")
    resolved["trace_id"] = context["trace_id"]
    resolved["labels"] = dict(context.get("labels", {}))

    alert = dict(resolved.get("alert") or {})
    alert["metric"] = context["metric"]
    alert["timestamp"] = context["timestamp"].isoformat()
    resolved["alert"] = alert
    return resolved


def build_metric_query(
    context: Dict[str, Any],
    settings: DataSourceSettings,
    metric: str,
) -> Tuple[str, int, int, int]:
    alert_mapping = context.get("alert_mapping")
    metric_mapping = settings.metrics.get(metric)

    if alert_mapping and alert_mapping.metric_query and (
        not alert_mapping.metric or alert_mapping.metric == metric
    ):
        query = alert_mapping.metric_query
        lookback = alert_mapping.metric_lookback_seconds
        post_alert = alert_mapping.metric_post_alert_seconds
        step = alert_mapping.metric_step_seconds
    elif metric_mapping:
        query = metric_mapping.query
        lookback = metric_mapping.lookback_seconds
        post_alert = metric_mapping.post_alert_seconds
        step = metric_mapping.step_seconds
    else:
        raise IncidentContextError([f"metric '{metric}' has no query mapping"])

    values = {
        **context.get("labels", {}),
        "service": context["service"],
        "environment": context["environment"],
        "cluster": context.get("cluster") or "",
        "namespace": context.get("namespace") or "",
        "metric": metric,
    }
    return render_template(query, values), lookback, post_alert, step


def resolve_time_range(
    context: Dict[str, Any],
    *,
    lookback_seconds: int,
    post_alert_seconds: int,
    requested_start: Optional[str] = None,
    requested_end: Optional[str] = None,
    max_window_seconds: int = 6 * 3600,
) -> Tuple[datetime, datetime]:
    alert_time = context["timestamp"]
    now = utc_now()
    reference_time = min(alert_time, now)
    default_start = reference_time - timedelta(seconds=lookback_seconds)
    default_end = min(
        now,
        reference_time + timedelta(seconds=post_alert_seconds),
    )
    if default_end <= default_start:
        default_end = default_start + timedelta(seconds=60)

    start = parse_timestamp(requested_start) or default_start
    end = parse_timestamp(requested_end) or default_end
    if start > end:
        start, end = end, start

    earliest = reference_time - timedelta(seconds=max_window_seconds)
    latest = min(now, reference_time + timedelta(seconds=max_window_seconds))
    start = max(start, earliest)
    end = min(end, latest)
    if end <= start:
        end = start + timedelta(seconds=60)
    return ensure_utc(start), ensure_utc(end)


def safe_identifier(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", value)
