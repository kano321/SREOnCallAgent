"""Elasticsearch log search adapter."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from src.api import metrics
from src.datasources.config import (
    ElasticsearchMapping,
    HttpDataSourceConfig,
)
from src.datasources.contracts import (
    DataSourceResponse,
    DataSourceStatus,
    LogQueryRequest,
)
from src.datasources.resilience import (
    CircuitOpenError,
    DataSourceError,
    retry_delay,
    shared_circuit_breaker,
)


SECRET_PATTERNS = [
    re.compile(
        r"(?i)\b(password|passwd|token|secret|api[_-]?key|authorization|cookie)"
        r"(\s*[:=]\s*)([^\s,;]+)"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
]


def redact_log_text(value: Any) -> str:
    text = "" if value is None else str(value)
    text = SECRET_PATTERNS[1].sub("Bearer [REDACTED]", text)
    text = SECRET_PATTERNS[0].sub(r"\1\2[REDACTED]", text)
    text = SECRET_PATTERNS[2].sub("[REDACTED_PHONE]", text)
    return text


def _source_value(source: Dict[str, Any], path: str) -> Any:
    if path in source:
        return source[path]
    current: Any = source
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


class ElasticsearchClient:
    def __init__(
        self,
        config: HttpDataSourceConfig,
        mapping: ElasticsearchMapping,
        *,
        source_name: str = "elasticsearch:default",
        http_client: Optional[httpx.Client] = None,
    ):
        self.config = config
        self.mapping = mapping
        self.source_name = source_name
        self.http_client = http_client
        self.breaker = shared_circuit_breaker(
            f"{source_name}|{config.url}",
            failure_threshold=config.circuit_failure_threshold,
            recovery_seconds=config.circuit_recovery_seconds,
        )

    def query_range(self, request: LogQueryRequest) -> DataSourceResponse:
        started = time.perf_counter()
        body = self._build_query(request)
        try:
            payload = self._request_with_retries(body)
            response = self._normalize(payload, request, body, started)
        except CircuitOpenError as exc:
            response = self._error(request, exc.error_type, str(exc), started)
        except DataSourceError as exc:
            response = self._error(request, exc.error_type, str(exc), started)
        except Exception as exc:
            response = self._error(
                request,
                "unexpected_error",
                str(exc),
                started,
            )
        self._record(response, "search")
        return response

    def _build_query(self, request: LogQueryRequest) -> Dict[str, Any]:
        fields = self.mapping.fields
        filters: List[Dict[str, Any]] = [
            {"term": {fields.service: request.service}},
            {"term": {fields.environment: request.environment}},
            {
                "range": {
                    fields.timestamp: {
                        "gte": request.start.isoformat(),
                        "lte": request.end.isoformat(),
                    }
                }
            },
        ]
        if request.cluster:
            filters.append({"term": {fields.cluster: request.cluster}})
        if request.namespace:
            filters.append({"term": {fields.namespace: request.namespace}})
        if request.level:
            filters.append({"term": {fields.level: request.level}})

        must: List[Dict[str, Any]] = []
        if request.text.strip():
            must.append(
                {
                    "simple_query_string": {
                        "query": request.text.strip(),
                        "fields": [fields.message, fields.exception],
                        "default_operator": "and",
                        "flags": "AND|OR|NOT|PHRASE|PREFIX",
                        "lenient": True,
                    }
                }
            )

        return {
            "size": request.max_results,
            "track_total_hits": True,
            "_source": list(dict.fromkeys(fields.model_dump().values())),
            "query": {"bool": {"filter": filters, "must": must}},
            "sort": [{fields.timestamp: {"order": "desc", "unmapped_type": "date"}}],
        }

    def _request_with_retries(self, body: Dict[str, Any]) -> Dict[str, Any]:
        last_error: Optional[DataSourceError] = None
        path = f"/{quote(self.mapping.index, safe='*,-_.')}/_search"
        for attempt in range(self.config.max_retries + 1):
            self.breaker.before_call()
            try:
                response = self._http_post(path, body)
                if response.status_code in (401, 403):
                    raise DataSourceError(
                        "auth_error",
                        f"Elasticsearch rejected authentication "
                        f"({response.status_code})",
                        status_code=response.status_code,
                    )
                if response.status_code == 404:
                    raise DataSourceError(
                        "index_not_found",
                        f"Elasticsearch index pattern not found: "
                        f"{self.mapping.index}",
                        status_code=404,
                    )
                if response.status_code == 429:
                    raise DataSourceError(
                        "rate_limited",
                        "Elasticsearch rate limit exceeded",
                        retryable=True,
                        status_code=429,
                    )
                if response.status_code >= 500:
                    raise DataSourceError(
                        "server_error",
                        f"Elasticsearch returned HTTP {response.status_code}",
                        retryable=True,
                        status_code=response.status_code,
                    )
                if response.status_code >= 400:
                    raise DataSourceError(
                        "request_error",
                        f"Elasticsearch returned HTTP {response.status_code}: "
                        f"{response.text[:300]}",
                        status_code=response.status_code,
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise DataSourceError(
                        "invalid_response",
                        "Elasticsearch returned invalid JSON",
                    ) from exc
                self.breaker.record_success()
                return payload
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = DataSourceError(
                    "timeout" if isinstance(exc, httpx.TimeoutException)
                    else "network_error",
                    str(exc),
                    retryable=True,
                )
                self.breaker.record_failure()
            except DataSourceError as exc:
                last_error = exc
                if exc.retryable:
                    self.breaker.record_failure()
                if not exc.retryable:
                    raise
            if attempt < self.config.max_retries and last_error:
                time.sleep(retry_delay(attempt))
        raise last_error or DataSourceError(
            "request_error",
            "Elasticsearch query failed",
        )

    def _http_post(self, path: str, body: Dict[str, Any]) -> httpx.Response:
        headers = {**self.config.headers, "Content-Type": "application/json"}
        auth = None
        if self.config.api_key:
            headers["Authorization"] = f"ApiKey {self.config.api_key}"
        elif self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        elif self.config.username:
            auth = httpx.BasicAuth(
                self.config.username,
                self.config.password or "",
            )
        if self.config.tenant_id:
            headers.setdefault("X-Tenant-Id", self.config.tenant_id)

        url = self.config.url.rstrip("/") + path
        if self.http_client is not None:
            return self.http_client.post(url, json=body, headers=headers, auth=auth)
        with httpx.Client(
            timeout=httpx.Timeout(
                self.config.timeout_seconds,
                connect=self.config.connect_timeout_seconds,
            ),
            verify=self.config.ca_cert_path or self.config.verify_tls,
            headers=headers,
            auth=auth,
            cert=self._client_certificate(),
        ) as client:
            return client.post(url, json=body)

    def _client_certificate(self):
        if not self.config.client_cert_path:
            return None
        if not self.config.client_key_path:
            return self.config.client_cert_path
        return (
            self.config.client_cert_path,
            self.config.client_key_path,
        )

    def _normalize(
        self,
        payload: Dict[str, Any],
        request: LogQueryRequest,
        body: Dict[str, Any],
        started: float,
    ) -> DataSourceResponse:
        fields = self.mapping.fields
        hits_block = payload.get("hits") or {}
        hits = hits_block.get("hits") or []
        total_value = hits_block.get("total", len(hits))
        if isinstance(total_value, dict):
            total = int(total_value.get("value", len(hits)))
        else:
            total = int(total_value or 0)

        records: List[Dict[str, Any]] = []
        char_count = 0
        truncated = total > len(hits)
        level_counts: Counter[str] = Counter()
        for hit in hits:
            source = hit.get("_source") or {}
            message = redact_log_text(_source_value(source, fields.message))
            exception = redact_log_text(_source_value(source, fields.exception))
            remaining = request.max_characters - char_count
            if remaining <= 0:
                truncated = True
                break
            combined = message + (f"\n{exception}" if exception else "")
            if len(combined) > remaining:
                combined = combined[:remaining]
                truncated = True
            char_count += len(combined)
            level = str(_source_value(source, fields.level) or "")
            level_counts[level or "UNKNOWN"] += 1
            records.append(
                {
                    "timestamp": _source_value(source, fields.timestamp),
                    "level": level,
                    "message": combined,
                    "service": _source_value(source, fields.service),
                    "environment": _source_value(source, fields.environment),
                    "cluster": _source_value(source, fields.cluster),
                    "namespace": _source_value(source, fields.namespace),
                    "pod": _source_value(source, fields.pod),
                    "container": _source_value(source, fields.container),
                    "trace_id": _source_value(source, fields.trace_id),
                    "host": _source_value(source, fields.host),
                }
            )

        status = DataSourceStatus.SUCCESS if records else DataSourceStatus.NO_DATA
        summary = {
            "total_hits": total,
            "returned_hits": len(records),
            "character_count": char_count,
            "level_counts": dict(level_counts),
            "index": self.mapping.index,
        }
        return DataSourceResponse(
            source=self.source_name,
            query=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            time_range=request.time_range().to_json(),
            data=records,
            summary=summary,
            truncated=truncated,
            warnings=[
                json.dumps(item, ensure_ascii=False)
                for item in (
                    payload.get("_shards", {}).get("failures") or []
                )
            ],
            trace_id=request.trace_id,
            status=status,
            duration_ms=self._elapsed_ms(started),
        )

    def _error(
        self,
        request: LogQueryRequest,
        error_type: str,
        message: str,
        started: Optional[float] = None,
    ) -> DataSourceResponse:
        return DataSourceResponse.error(
            source=self.source_name,
            query=request.text,
            request=request,
            error_type=error_type,
            message=message,
            trace_id=request.trace_id,
            duration_ms=self._elapsed_ms(started),
        )

    def _record(self, response: DataSourceResponse, operation: str) -> None:
        metrics.DATASOURCE_REQUESTS.labels(
            self.source_name,
            operation,
            response.status.value,
            response.error_type or "",
        ).inc()
        metrics.DATASOURCE_DURATION.labels(
            self.source_name,
            operation,
        ).observe(response.duration_ms / 1000)
        if response.truncated:
            metrics.DATASOURCE_TRUNCATED.labels(
                self.source_name,
                operation,
            ).inc()

    @staticmethod
    def _elapsed_ms(started: Optional[float]) -> int:
        return int((time.perf_counter() - started) * 1000) if started else 0
