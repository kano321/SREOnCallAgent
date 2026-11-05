import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from src.api import metrics
from src.datasources.config import (
    DataSourceConfigError,
    DataSourceSettings,
    load_data_source_settings,
)
from src.datasources.context import (
    IncidentContextError,
    build_metric_query,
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


class MetricQueryTool:
    """
    Queries fixture or live Prometheus time-series data for the incident.

    Input is a mapped metric name or JSON metric request. The tool always keeps
    service, environment, data source, and time range scoped to the incident.
    """

    name = "metric_query"
    description = (
        "Query time-series metrics for the incident service. "
        'Input should be JSON such as {"metric":"db_pool_active_connections"}. '
        "The tool resolves service, environment, data source, query template, "
        "and bounded time range from the incident."
    )

    def __init__(
        self,
        incident_data: Dict[str, Any],
        *,
        settings: Optional[DataSourceSettings] = None,
        client: Optional[PrometheusClient] = None,
    ):
        self.incident = incident_data
        self.metrics: Dict[str, Dict] = incident_data.get("metrics", {})
        self.service: str = incident_data.get("service", "unknown")
        self.settings = settings or load_data_source_settings()
        self.client = client
        self.last_response: Optional[DataSourceResponse] = None

    def run(self, metric_name: str) -> str:
        if self.settings.mode == "live":
            return self._run_live(metric_name)
        return self._run_sample(metric_name)

    def _run_sample(self, metric_name: str) -> str:
        query = metric_name.lower().strip()
        matched = {k: v for k, v in self.metrics.items() if query in k.lower()}
        alert = self.incident.get("alert") or {}
        timestamp = self._sample_timestamp(alert.get("timestamp"))
        response = DataSourceResponse(
            source="sample:metrics",
            query=metric_name,
            time_range={
                "start": (timestamp - timedelta(minutes=5)).isoformat(),
                "end": timestamp.isoformat(),
            },
            data=[
                {"metric": name, "samples": values}
                for name, values in matched.items()
            ],
            summary={
                "series_count": len(matched),
                "available_metrics": sorted(self.metrics),
            },
            trace_id=self.incident.get("trace_id") or "sample",
            status=(
                DataSourceStatus.SUCCESS
                if matched
                else DataSourceStatus.NO_DATA
            ),
        )
        self.last_response = response

        if not matched:
            available = ", ".join(self.metrics.keys())
            return (
                f"No metrics found matching '{metric_name}' for {self.service}.\n"
                f"Available metrics: {available}"
            )

        lines = [f"Metrics for {self.service} matching '{metric_name}':"]
        for name, values in matched.items():
            series = " | ".join(f"{t}: {v}" for t, v in sorted(values.items()))
            lines.append(f"  {name}: [{series}]")
        return "\n".join(lines)

    def _run_live(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
        source = "mapping"
        try:
            context = resolve_incident_context(self.incident, self.settings)
            requested_service = str(payload.get("service", "")).strip()
            requested_environment = str(payload.get("environment", "")).strip()
            if requested_service and requested_service != context["service"]:
                raise IncidentContextError(
                    ["tool query cannot change the incident service"]
                )
            if requested_environment and (
                requested_environment != context["environment"]
            ):
                raise IncidentContextError(
                    ["tool query cannot change the incident environment"]
                )

            metric = str(payload.get("metric") or plain_query).strip()
            if not metric:
                raise IncidentContextError(["metric is required"])

            query, lookback, post_alert, step = build_metric_query(
                context,
                self.settings,
                metric,
            )
            requested_query = str(payload.get("query") or "").strip()
            allow_raw = os.getenv("ALLOW_RAW_PROMQL", "false").lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            if requested_query:
                if not allow_raw:
                    raise IncidentContextError(
                        ["raw PromQL is disabled; provide a mapped metric name"]
                    )
                query = requested_query

            start, end = resolve_time_range(
                context,
                lookback_seconds=lookback,
                post_alert_seconds=post_alert,
                requested_start=payload.get("start"),
                requested_end=payload.get("end"),
            )
            request = MetricQueryRequest(
                service=context["service"],
                environment=context["environment"],
                cluster=context.get("cluster"),
                namespace=context.get("namespace"),
                start=start,
                end=end,
                trace_id=context["trace_id"],
                metric=metric,
                query=query,
                step_seconds=int(payload.get("step_seconds") or step),
                max_points=int(payload.get("max_points") or 240),
                max_series=int(payload.get("max_series") or 20),
                max_results=int(payload.get("max_series") or 20),
            )
            client = self.client or self._build_client(context)
            response = client.query_range(request)
        except (DataSourceConfigError, IncidentContextError, ValueError) as exc:
            error_type = "mapping_error"
            metrics.DATASOURCE_MAPPING_ERRORS.labels(source, error_type).inc()
            response = DataSourceResponse.error(
                source=source,
                query=plain_query,
                request=None,
                error_type=error_type,
                message=str(exc),
                trace_id=str(self.incident.get("trace_id") or ""),
            )

        self.last_response = response
        return response.render_text()

    def _build_client(self, context: Dict[str, Any]) -> PrometheusClient:
        service_mapping = context["service_mapping"]
        config = self.settings.prometheus(service_mapping.prometheus)
        return PrometheusClient(
            config,
            source_name=f"prometheus:{service_mapping.prometheus}",
        )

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
