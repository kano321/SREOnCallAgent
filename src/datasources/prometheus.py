"""Prometheus query_range adapter."""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from src.api import metrics
from src.datasources.config import HttpDataSourceConfig
from src.datasources.contracts import (
    DataSourceResponse,
    DataSourceStatus,
    MetricQueryRequest,
)
from src.datasources.resilience import (
    CircuitOpenError,
    DataSourceError,
    retry_delay,
    shared_circuit_breaker,
)


class PrometheusClient:
    def __init__(
        self,
        config: HttpDataSourceConfig,
        *,
        source_name: str = "prometheus:default",
        http_client: Optional[httpx.Client] = None,
    ):
        self.config = config
        self.source_name = source_name
        self.http_client = http_client
        self.breaker = shared_circuit_breaker(
            f"{source_name}|{config.url}",
            failure_threshold=config.circuit_failure_threshold,
            recovery_seconds=config.circuit_recovery_seconds,
        )

    def query_range(self, request: MetricQueryRequest) -> DataSourceResponse:
        if not request.query:
            return self._error(
                request,
                "mapping_error",
                "No PromQL query was resolved for the requested metric",
            )

        started = time.perf_counter()
        effective_step = max(
            request.step_seconds,
            math.ceil(
                (request.end - request.start).total_seconds()
                / request.max_points
            ),
            1,
        )
        try:
            payload = self._request_with_retries(
                request.query,
                request.start,
                request.end,
                effective_step,
            )
            response = self._normalize(
                payload,
                request,
                effective_step,
                started,
            )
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
        self._record(response, "query_range")
        return response

    def _request_with_retries(
        self,
        query: str,
        start: datetime,
        end: datetime,
        step: int,
    ) -> Dict[str, Any]:
        params = {
            "query": query,
            "start": start.timestamp(),
            "end": end.timestamp(),
            "step": step,
        }
        last_error: Optional[DataSourceError] = None
        for attempt in range(self.config.max_retries + 1):
            self.breaker.before_call()
            try:
                response = self._http_get("/api/v1/query_range", params=params)
                if response.status_code in (401, 403):
                    raise DataSourceError(
                        "auth_error",
                        f"Prometheus rejected authentication ({response.status_code})",
                        status_code=response.status_code,
                    )
                if response.status_code == 429:
                    raise DataSourceError(
                        "rate_limited",
                        "Prometheus rate limit exceeded",
                        retryable=True,
                        status_code=429,
                    )
                if response.status_code >= 500:
                    raise DataSourceError(
                        "server_error",
                        f"Prometheus returned HTTP {response.status_code}",
                        retryable=True,
                        status_code=response.status_code,
                    )
                if response.status_code >= 400:
                    raise DataSourceError(
                        "request_error",
                        f"Prometheus returned HTTP {response.status_code}: "
                        f"{response.text[:300]}",
                        status_code=response.status_code,
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise DataSourceError(
                        "invalid_response",
                        "Prometheus returned invalid JSON",
                    ) from exc

                if payload.get("status") != "success":
                    raise DataSourceError(
                        payload.get("errorType") or "query_error",
                        payload.get("error") or "Prometheus query failed",
                    )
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
            "Prometheus query failed",
        )

    def _http_get(self, path: str, params: Dict[str, Any]) -> httpx.Response:
        headers = dict(self.config.headers)
        auth = None
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        elif self.config.username:
            auth = httpx.BasicAuth(
                self.config.username,
                self.config.password or "",
            )
        if self.config.tenant_id:
            headers.setdefault("X-Scope-OrgID", self.config.tenant_id)

        if self.http_client is not None:
            return self.http_client.get(
                self.config.url.rstrip("/") + path,
                params=params,
                headers=headers,
                auth=auth,
            )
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
            return client.get(
                self.config.url.rstrip("/") + path,
                params=params,
            )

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
        request: MetricQueryRequest,
        effective_step: int,
        started: float,
    ) -> DataSourceResponse:
        data_block = payload.get("data") or {}
        result_type = data_block.get("resultType", "unknown")
        raw_result = data_block.get("result")
        truncated = effective_step > request.step_seconds

        records: List[Dict[str, Any]] = []
        series_summaries: List[Dict[str, Any]] = []

        if result_type == "matrix":
            available_series = raw_result or []
            if len(available_series) > request.max_series:
                available_series = available_series[: request.max_series]
                truncated = True
            for item in available_series:
                samples = self._samples(item.get("values") or [], request.max_points)
                if len(item.get("values") or []) > len(samples):
                    truncated = True
                record = {
                    "metric": item.get("metric", {}),
                    "samples": samples,
                }
                records.append(record)
                series_summaries.append(self._series_summary(record))
        elif result_type == "vector":
            available_series = raw_result or []
            if len(available_series) > request.max_series:
                available_series = available_series[: request.max_series]
                truncated = True
            for item in available_series:
                samples = self._samples(
                    [item.get("value")] if item.get("value") else [],
                    request.max_points,
                )
                record = {
                    "metric": item.get("metric", {}),
                    "samples": samples,
                }
                records.append(record)
                series_summaries.append(self._series_summary(record))
        elif result_type == "scalar":
            samples = self._samples([raw_result], request.max_points)
            if samples:
                record = {"metric": {}, "samples": samples}
                records.append(record)
                series_summaries.append(self._series_summary(record))
        elif raw_result not in (None, [], {}):
            records.append({"result_type": result_type, "result": raw_result})

        has_samples = any(record.get("samples") for record in records)
        status = (
            DataSourceStatus.SUCCESS
            if records and (has_samples or result_type not in {
                "matrix",
                "vector",
                "scalar",
            })
            else DataSourceStatus.NO_DATA
        )
        summary = {
            "result_type": result_type,
            "series_count": len(records),
            "sample_count": sum(len(r.get("samples", [])) for r in records),
            "effective_step_seconds": effective_step,
            "series": series_summaries,
        }
        return DataSourceResponse(
            source=self.source_name,
            query=request.query or request.metric,
            time_range=request.time_range().to_json(),
            data=records,
            summary=summary,
            truncated=truncated,
            warnings=list(payload.get("warnings") or []),
            trace_id=request.trace_id,
            status=status,
            duration_ms=self._elapsed_ms(started),
        )

    @staticmethod
    def _samples(values: List[Any], max_points: int) -> List[Dict[str, Any]]:
        values = values[:max_points]
        samples = []
        for item in values:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            try:
                timestamp = datetime.fromtimestamp(
                    float(item[0]),
                    tz=timezone.utc,
                ).isoformat()
                value = float(item[1])
            except (TypeError, ValueError, OverflowError):
                continue
            samples.append({"timestamp": timestamp, "value": value})
        return samples

    @staticmethod
    def _series_summary(record: Dict[str, Any]) -> Dict[str, Any]:
        samples = record.get("samples") or []
        values = [sample["value"] for sample in samples]
        return {
            "metric": record.get("metric", {}),
            "points": len(values),
            "first": values[0] if values else None,
            "last": values[-1] if values else None,
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "avg": round(sum(values) / len(values), 6) if values else None,
            "delta": round(values[-1] - values[0], 6) if values else None,
        }

    def _error(
        self,
        request: MetricQueryRequest,
        error_type: str,
        message: str,
        started: Optional[float] = None,
    ) -> DataSourceResponse:
        return DataSourceResponse.error(
            source=self.source_name,
            query=request.query or request.metric,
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
