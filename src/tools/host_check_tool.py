"""Read-only host health check tool (sample fixture or live node_exporter via Prometheus)."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.api import metrics
from src.datasources.config import (
    DataSourceConfigError,
    DataSourceSettings,
    PROJECT_ROOT,
    load_data_source_settings,
)
from src.datasources.context import (
    IncidentContextError,
    resolve_incident_context,
    resolve_time_range,
)
from src.datasources.contracts import (
    DataSourceResponse,
    DataSourceStatus,
    MetricQueryRequest,
)
from src.datasources.prometheus import PrometheusClient
from src.datasources.query import parse_tool_query

ALLOWED_CHECKS = (
    "cpu_load",
    "memory_usage",
    "disk_usage",
    "inode_usage",
    "listening_ports",
    "processes",
)

DEFAULT_FIXTURE_PATH = PROJECT_ROOT / "data" / "fixtures" / "host_snapshot.json"
DEFAULT_MAX_CHARACTERS = 12000
DEFAULT_MAX_SERIES = 20
INVENTORY_CHECKS = ("listening_ports", "processes")
INVENTORY_MAX_SERIES = 50
# Top-process snapshots carry one series per PID/comm and are only supporting
# evidence for application alerts; keep their budget small so they cannot
# crowd out business metrics from the investigation context.
PROCESSES_MAX_SERIES = 10
PROCESSES_MAX_POINTS = 30
PROCESSES_MAX_CHARACTERS = 4000
INSTANCE_PATTERN = re.compile(r"^[A-Za-z0-9._:-]+$")


def _default_max_series(check: str) -> int:
    if check == "processes":
        return PROCESSES_MAX_SERIES
    if check in INVENTORY_CHECKS:
        return INVENTORY_MAX_SERIES
    return DEFAULT_MAX_SERIES


def _load_allowed_instances() -> Optional[set[str]]:
    raw = os.getenv("HOST_CHECK_ALLOWED_INSTANCES", "").strip()
    if not raw:
        return None
    return {item.strip() for item in raw.split(",") if item.strip()}


def _max_characters() -> int:
    try:
        value = int(os.getenv("HOST_CHECK_MAX_CHARACTERS", str(DEFAULT_MAX_CHARACTERS)))
        return max(200, min(value, 100000))
    except ValueError:
        return DEFAULT_MAX_CHARACTERS


class HostCheckTool:
    """
    Controlled, read-only host health inspection tool.

    - In `sample` mode, reads fixed fixture `data/fixtures/host_snapshot.json`.
    - In `live` mode, queries host-level `node_exporter` metrics through
      Prometheus using fixed PromQL templates from `config/data_sources.yaml`
      (`host_metrics` section). Listening-port and top-process lists come from
      the read-only `host-inventory` textfile collector. It NEVER injects a
      `service` label into node_exporter metrics, NEVER modifies incident
      context, NEVER executes shell commands, NEVER accepts raw PromQL, and
      NEVER falls back to fixture data on live errors/no_data.
    """

    name = "host_check"
    description = (
        "Inspect host-level health (read-only). Allowed checks: "
        + ", ".join(ALLOWED_CHECKS)
        + '. Input should be JSON such as {"check":"disk_usage"} '
        'or {"check":"cpu_load","instance":"node-exporter:9100"}. '
        "No shell commands, SSH, file paths, or raw PromQL are allowed."
    )

    def __init__(
        self,
        incident_data: Dict[str, Any],
        *,
        settings: Optional[DataSourceSettings] = None,
        client: Optional[PrometheusClient] = None,
        fixture_path: Optional[Path] = None,
    ):
        self.incident = incident_data
        self.settings = settings or load_data_source_settings()
        self.client = client
        self._fixture_path = fixture_path or DEFAULT_FIXTURE_PATH
        self.last_response: Optional[DataSourceResponse] = None

    def run(self, raw_query: str) -> str:
        if self.settings.mode == "live":
            return self._run_live(raw_query)
        return self._run_sample(raw_query)

    def _run_sample(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
        trace_id = str(self.incident.get("trace_id") or "sample")
        max_chars = _max_characters()

        if self._reject_forbidden_fields(payload):
            response = DataSourceResponse.error(
                source="sample:host_check",
                query=plain_query,
                request=None,
                error_type="validation_error",
                message=self._reject_forbidden_fields(payload),
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        check = self._extract_check(payload, plain_query)
        if check not in ALLOWED_CHECKS:
            response = DataSourceResponse.error(
                source="sample:host_check",
                query=plain_query,
                request=None,
                error_type="validation_error",
                message=(
                    f"Unsupported host check '{check}'. "
                    f"Allowed checks: {', '.join(ALLOWED_CHECKS)}"
                ),
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        try:
            snapshot = json.loads(self._fixture_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            response = DataSourceResponse.error(
                source="sample:host_check",
                query=check,
                request=None,
                error_type="fixture_error",
                message=f"Failed to read host snapshot fixture: {exc}",
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        checks = snapshot.get("checks") or {}
        entry = checks.get(check)
        alert = self.incident.get("alert") or {}
        timestamp = self._sample_timestamp(alert.get("timestamp") or snapshot.get("collected_at"))
        time_range = {
            "start": (timestamp - timedelta(minutes=5)).isoformat(),
            "end": timestamp.isoformat(),
        }

        if not entry:
            response = DataSourceResponse(
                source="sample:host_check",
                query=check,
                time_range=time_range,
                data=[],
                summary={"message": f"No fixture data for check '{check}'", "host": snapshot.get("host")},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
            )
        else:
            response = DataSourceResponse(
                source="sample:host_check",
                query=check,
                time_range=time_range,
                data=[{"check": check, "host": snapshot.get("host"), "result": entry}],
                summary={
                    "host": snapshot.get("host"),
                    "check": check,
                    "message": str(entry.get("summary", ""))[:200],
                },
                trace_id=trace_id,
                status=DataSourceStatus.SUCCESS,
            )

        self.last_response = response
        return response.render_text(max_characters=max_chars)

    def _run_live(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
        source = "mapping:host_check"
        max_chars = _max_characters()
        max_series = DEFAULT_MAX_SERIES
        check = ""
        trace_id = str(self.incident.get("trace_id") or "")

        try:
            forbidden_msg = self._reject_forbidden_fields(payload)
            if forbidden_msg:
                raise IncidentContextError([forbidden_msg])

            context = resolve_incident_context(self.incident, self.settings)
            trace_id = context["trace_id"]

            requested_service = str(payload.get("service", "")).strip()
            requested_environment = str(payload.get("environment", "")).strip()
            requested_cluster = str(payload.get("cluster", "")).strip()
            if requested_service and requested_service != context["service"]:
                raise IncidentContextError(["tool query cannot change the incident service"])
            if requested_environment and requested_environment != context["environment"]:
                raise IncidentContextError(["tool query cannot change the incident environment"])
            if requested_cluster and context.get("cluster") and requested_cluster != context["cluster"]:
                raise IncidentContextError(["tool query cannot change the incident cluster"])

            check = self._extract_check(payload, plain_query)
            if check not in ALLOWED_CHECKS:
                raise IncidentContextError(
                    [
                        f"Unsupported host check '{check}'. "
                        f"Allowed checks: {', '.join(ALLOWED_CHECKS)}"
                    ]
                )

            mapping = self.settings.host_metrics.get(check)
            if mapping is None:
                return self._no_data_response(
                    query=check,
                    trace_id=trace_id,
                    message=(
                        f"No host_metrics mapping configured for '{check}'. "
                        "Enable node_exporter profile with: "
                        "docker compose --profile node-exporter up -d"
                    ),
                    max_chars=max_chars,
                )

            instance = str(payload.get("instance") or "").strip()
            instance_filter = ""
            if instance:
                if not INSTANCE_PATTERN.match(instance):
                    raise IncidentContextError([f"Invalid instance identifier '{instance}'"])
                allowed_instances = _load_allowed_instances()
                if allowed_instances is not None and instance not in allowed_instances:
                    raise IncidentContextError(
                        [f"Instance '{instance}' is not in HOST_CHECK_ALLOWED_INSTANCES"]
                    )
                escaped_instance = instance.replace("\\", "\\\\").replace('"', '\\"')
                instance_filter = f',instance="{escaped_instance}"'

            # Render host-level PromQL WITHOUT injecting any `service` label.
            promql = mapping.query.replace("{{instance_filter}}", instance_filter)

            start, end = resolve_time_range(
                context,
                lookback_seconds=mapping.lookback_seconds,
                post_alert_seconds=mapping.post_alert_seconds,
                requested_start=payload.get("start"),
                requested_end=payload.get("end"),
            )

            # Inventory checks expose one series per port/process. Listening
            # ports get a larger budget, while top processes are deliberately
            # capped so a busy host does not flood the LLM context.
            default_max_series = _default_max_series(check)
            max_series = min(
                max(1, int(payload.get("max_series") or default_max_series)),
                default_max_series,
            )

            # Use incident's resolved context only to satisfy MetricQueryRequest validation;
            # the actual PromQL comes strictly from host_metrics mapping.
            request = MetricQueryRequest(
                service=context["service"],
                environment=context["environment"],
                cluster=context.get("cluster"),
                namespace=context.get("namespace"),
                start=start,
                end=end,
                trace_id=trace_id,
                metric=f"host_{check}",
                query=promql,
                step_seconds=int(payload.get("step_seconds") or mapping.step_seconds),
                max_points=min(
                    max(1, int(payload.get("max_points") or 120)),
                    PROCESSES_MAX_POINTS if check == "processes" else 120,
                ),
                max_series=max_series,
                max_results=max_series,
            )
            client = self.client or self._build_client(context)
            response = client.query_range(request)
            if response.status == DataSourceStatus.NO_DATA:
                response.summary["message"] = (
                    f"No node_exporter samples returned for host check '{check}'. "
                    "Ensure the optional profile is running: "
                    "docker compose --profile node-exporter up -d"
                )
        except (DataSourceConfigError, IncidentContextError, ValueError) as exc:
            error_type = "mapping_error"
            metrics.DATASOURCE_MAPPING_ERRORS.labels(source, error_type).inc()
            response = DataSourceResponse.error(
                source=source,
                query=plain_query,
                request=None,
                error_type=error_type,
                message=str(exc),
                trace_id=trace_id,
            )

        self.last_response = response
        render_chars = (
            min(max_chars, PROCESSES_MAX_CHARACTERS)
            if check == "processes"
            else max_chars
        )
        return response.render_text(max_characters=render_chars, max_items=max_series)

    def _no_data_response(
        self,
        *,
        query: str,
        trace_id: str,
        message: str,
        max_chars: int,
    ) -> str:
        response = DataSourceResponse(
            source="prometheus:node-exporter",
            query=query,
            time_range={"start": "", "end": ""},
            data=[],
            summary={"message": message},
            trace_id=trace_id,
            status=DataSourceStatus.NO_DATA,
        )
        self.last_response = response
        return response.render_text(max_characters=max_chars)

    def _build_client(self, context: Dict[str, Any]) -> PrometheusClient:
        service_mapping = context["service_mapping"]
        config = self.settings.prometheus(service_mapping.prometheus)
        return PrometheusClient(
            config,
            source_name=f"prometheus:{service_mapping.prometheus}",
        )

    @staticmethod
    def _reject_forbidden_fields(payload: Dict[str, Any]) -> str:
        forbidden: List[str] = []
        for key in ("query", "promql", "cmd", "command", "shell", "path", "file", "ssh_host"):
            if payload.get(key) not in (None, ""):
                forbidden.append(key)
        if forbidden:
            return (
                f"Forbidden parameter(s): {', '.join(forbidden)}. "
                "host_check does not accept raw PromQL, shell commands, SSH targets, or file paths."
            )
        return ""

    @staticmethod
    def _extract_check(payload: Dict[str, Any], plain_query: str) -> str:
        raw = str(payload.get("check") or payload.get("metric") or plain_query).strip().lower()
        return raw

    @staticmethod
    def _sample_timestamp(value: Any) -> datetime:
        if isinstance(value, str):
            text = value[:-1] + "+00:00" if value.endswith("Z") else value
            try:
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except ValueError:
                pass
        return datetime.now(timezone.utc)
