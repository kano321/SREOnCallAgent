import os
import re
from typing import Any, Dict, List, Optional

from src.api import metrics
from src.datasources.config import (
    DataSourceConfigError,
    DataSourceSettings,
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
    LogQueryRequest,
)
from src.datasources.elasticsearch import ElasticsearchClient
from src.datasources.query import parse_tool_query


class LogSearchTool:
    """
    Searches fixture logs or live Elasticsearch entries.

    Input is a text query or JSON log request. Live queries always include
    service, environment, time range, and result-size constraints.
    """

    name = "log_search"
    description = (
        "Search incident logs in Elasticsearch. "
        'Input should be JSON such as {"text":"pool exhausted","level":"ERROR"}. '
        "The tool resolves service, environment, cluster, index, and a bounded "
        "time window from the incident."
    )

    def __init__(
        self,
        incident_data: Dict[str, Any],
        *,
        settings: Optional[DataSourceSettings] = None,
        client: Optional[ElasticsearchClient] = None,
    ):
        self.incident = incident_data
        self.logs: List[Dict] = incident_data.get("logs", [])
        self.service: str = incident_data.get("service", "unknown")
        self.settings = settings or load_data_source_settings()
        self.client = client
        self.last_response: Optional[DataSourceResponse] = None

    def run(self, query: str) -> str:
        if self.settings.mode == "live":
            return self._run_live(query)
        return self._run_sample(query)

    def _run_sample(self, query: str) -> str:
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            # Fall back to plain substring match if regex is invalid
            pattern = re.compile(re.escape(query), re.IGNORECASE)

        matches = [
            f"[{e['timestamp']}] [{e['level']:8s}] {e['message']}"
            for e in self.logs
            if pattern.search(e.get("message", "")) or pattern.search(e.get("level", ""))
        ]
        alert = self.incident.get("alert") or {}
        response = DataSourceResponse(
            source="sample:logs",
            query=query,
            time_range={
                "start": "",
                "end": "",
            },
            data=[
                {"message": match}
                for match in matches
            ],
            summary={
                "returned_hits": len(matches),
                "available_logs": len(self.logs),
                "alert_timestamp": alert.get("timestamp"),
            },
            trace_id=self.incident.get("trace_id") or "sample",
            status=(
                DataSourceStatus.SUCCESS
                if matches
                else DataSourceStatus.NO_DATA
            ),
        )
        self.last_response = response

        if not matches:
            return f"No log entries found matching '{query}' in {self.service} logs."
        return (
            f"Found {len(matches)} log entries matching '{query}':\n"
            + "\n".join(matches)
        )

    def _run_live(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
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

            alert_mapping = context.get("alert_mapping")
            default_text = alert_mapping.log_text if alert_mapping else ""
            default_level = alert_mapping.log_level if alert_mapping else None
            text = str(payload.get("text") or plain_query or default_text).strip()
            level = str(payload.get("level") or default_level or "").strip() or None
            lookback = (
                alert_mapping.log_lookback_seconds
                if alert_mapping
                else 600
            )
            post_alert = (
                alert_mapping.log_post_alert_seconds
                if alert_mapping
                else 120
            )
            start, end = resolve_time_range(
                context,
                lookback_seconds=lookback,
                post_alert_seconds=post_alert,
                requested_start=payload.get("start"),
                requested_end=payload.get("end"),
            )
            request = LogQueryRequest(
                service=context["service"],
                environment=context["environment"],
                cluster=context.get("cluster"),
                namespace=context.get("namespace"),
                start=start,
                end=end,
                trace_id=context["trace_id"],
                text=text,
                level=level,
                max_results=int(
                    payload.get("max_results")
                    or os.getenv("LOG_QUERY_MAX_RESULTS", "100")
                ),
                max_characters=int(
                    payload.get("max_characters")
                    or os.getenv("LOG_QUERY_MAX_CHARACTERS", "12000")
                ),
            )
            client = self.client or self._build_client(context)
            response = client.query_range(request)
        except (DataSourceConfigError, IncidentContextError, ValueError) as exc:
            error_type = "mapping_error"
            metrics.DATASOURCE_MAPPING_ERRORS.labels(
                "mapping",
                error_type,
            ).inc()
            response = DataSourceResponse.error(
                source="mapping",
                query=plain_query,
                request=None,
                error_type=error_type,
                message=str(exc),
                trace_id=str(self.incident.get("trace_id") or ""),
            )

        self.last_response = response
        return response.render_text()

    def _build_client(self, context: Dict[str, Any]) -> ElasticsearchClient:
        service_mapping = context["service_mapping"]
        config = self.settings.elasticsearch_client(
            service_mapping.elasticsearch
        )
        return ElasticsearchClient(
            config,
            self.settings.elasticsearch,
            source_name=f"elasticsearch:{service_mapping.elasticsearch}",
        )
