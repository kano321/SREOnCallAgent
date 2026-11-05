import json
from datetime import datetime, timezone

import httpx
import pytest

from src.datasources.config import (
    DataSourceConfigError,
    HttpDataSourceConfig,
    load_data_source_settings,
    render_template,
    validate_runtime_settings,
)
from src.datasources.context import (
    IncidentContextError,
    resolve_incident_context,
)
from src.datasources.contracts import (
    DataSourceResponse,
    DataSourceStatus,
    LogQueryRequest,
    MetricQueryRequest,
)
from src.datasources.elasticsearch import ElasticsearchClient, redact_log_text
from src.datasources.prometheus import PrometheusClient
from src.datasources.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    shared_circuit_breaker,
)
from src.tools.log_search_tool import LogSearchTool
from src.tools.metric_query_tool import MetricQueryTool


def _incident(service="checkout-service", metric="db_pool_active_connections"):
    return {
        "incident_id": "alert-test",
        "service": service,
        "severity": "P1",
        "environment": "development",
        "cluster": "local",
        "alertname": "DBConnectionPoolSaturation",
        "trace_id": "trace-test",
        "labels": {
            "alertname": "DBConnectionPoolSaturation",
            "service": service,
            "environment": "development",
            "cluster": "local",
            "metric": metric,
        },
        "alert": {
            "metric": metric,
            "value": 10,
            "threshold": 8,
            "timestamp": "2026-11-04T10:00:00Z",
        },
        "metrics": {},
        "logs": [],
    }


def _metric_request(**overrides):
    values = {
        "service": "checkout-service",
        "environment": "development",
        "cluster": "local",
        "start": datetime(2026, 11, 4, 9, 30, tzinfo=timezone.utc),
        "end": datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc),
        "trace_id": "trace-test",
        "metric": "db_pool_active_connections",
        "query": 'db_pool_active_connections{service="checkout-service"}',
        "step_seconds": 30,
        "max_points": 10,
        "max_series": 2,
        "max_results": 2,
    }
    values.update(overrides)
    return MetricQueryRequest(**values)


def _log_request(**overrides):
    values = {
        "service": "checkout-service",
        "environment": "development",
        "cluster": "local",
        "start": datetime(2026, 11, 4, 9, 55, tzinfo=timezone.utc),
        "end": datetime(2026, 11, 4, 10, 1, tzinfo=timezone.utc),
        "trace_id": "trace-test",
        "text": "pool exhausted",
        "level": "ERROR",
        "max_results": 10,
        "max_characters": 2000,
    }
    values.update(overrides)
    return LogQueryRequest(**values)


def test_data_source_config_loads_services_and_env_override(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    monkeypatch.setenv("ELK_URL", "http://elk.test:9200")

    settings = load_data_source_settings()

    assert settings.mode == "live"
    assert settings.elasticsearch.index == "sre-logs-*"
    assert settings.services["checkout-service"].environment == "development"
    assert settings.elasticsearch_client("default").url == "http://elk.test:9200"


def test_context_resolves_mapped_environment_and_rejects_unknown_service(
    monkeypatch,
):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    incident = _incident()
    incident["environment"] = None
    incident["labels"].pop("environment")

    context = resolve_incident_context(incident, settings)
    assert context["environment"] == "development"

    incident["service"] = "not-mapped"
    incident["labels"]["service"] = "not-mapped"
    with pytest.raises(IncidentContextError, match="not mapped"):
        resolve_incident_context(incident, settings)


def test_context_redacts_sensitive_labels_from_model_visible_incident(
    monkeypatch,
):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    incident = _incident()
    incident["labels"]["token"] = "secret-value"

    context = resolve_incident_context(incident, settings)

    assert context["labels"]["token"] == "[REDACTED]"
    assert incident["labels"]["token"] == "secret-value"


def test_context_rejects_missing_required_live_fields(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    incident = _incident()
    incident["service"] = None
    incident["labels"].pop("service")
    incident["alertname"] = "UnknownAlert"
    incident["labels"]["alertname"] = "UnknownAlert"
    incident["alert"]["metric"] = None
    incident["alert"]["timestamp"] = ""
    incident["labels"].pop("metric")

    with pytest.raises(IncidentContextError) as exc:
        resolve_incident_context(incident, settings)

    assert "service is required" in exc.value.errors
    assert "metric is required" in exc.value.errors
    assert "alert startsAt is required" in exc.value.errors


def test_unknown_data_source_is_explicit(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()

    with pytest.raises(DataSourceConfigError, match="Unknown prometheus"):
        settings.prometheus("missing")


def test_production_rejects_sample_mode():
    settings = load_data_source_settings()
    settings.mode = "sample"

    with pytest.raises(DataSourceConfigError, match="must be 'live'"):
        validate_runtime_settings("production", settings)

    settings.mode = "live"
    validate_runtime_settings("production", settings)


def test_circuit_breaker_opens_and_recovers(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(
        "src.datasources.resilience.time.monotonic",
        lambda: clock[0],
    )
    breaker = CircuitBreaker(failure_threshold=2, recovery_seconds=10)

    breaker.before_call()
    breaker.record_failure()
    breaker.before_call()
    breaker.record_failure()

    with pytest.raises(CircuitOpenError):
        breaker.before_call()

    clock[0] += 11
    breaker.before_call()
    breaker.record_success()
    breaker.before_call()


def test_data_source_circuit_breaker_is_shared_by_source():
    first = shared_circuit_breaker(
        "test-source|http://example.test",
        failure_threshold=2,
        recovery_seconds=10,
    )
    second = shared_circuit_breaker(
        "test-source|http://example.test",
        failure_threshold=2,
        recovery_seconds=10,
    )
    assert first is second


def test_query_template_escapes_promql_label_values():
    rendered = render_template(
        'metric{service="{{service}}"}',
        {"service": 'checkout"}\nor_metric{x="'},
    )
    assert rendered == (
        'metric{service="checkout\\"}\\nor_metric{x=\\""}'
    )


def test_prometheus_query_range_normalizes_matrix():
    def handler(request):
        assert request.url.path == "/api/v1/query_range"
        assert request.url.params["query"] == (
            'db_pool_active_connections{service="checkout-service"}'
        )
        assert request.url.params["step"] == "180"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {
                            "metric": {"service": "checkout-service"},
                            "values": [
                                [1762248600, "4"],
                                [1762248630, "10"],
                            ],
                        }
                    ],
                },
                "warnings": ["partial result"],
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = PrometheusClient(
        HttpDataSourceConfig(
            url="http://prometheus.test",
            max_retries=0,
        ),
        http_client=http_client,
    )

    response = client.query_range(_metric_request())

    assert response.status == DataSourceStatus.SUCCESS
    assert response.data[0]["samples"][-1]["value"] == 10
    assert response.summary["series"][0]["delta"] == 6
    assert response.summary["effective_step_seconds"] == 180
    assert response.truncated is True
    assert response.warnings == ["partial result"]
    assert response.error_type is None


def test_prometheus_vector_and_no_data():
    def handler(_request):
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [
                        {
                            "metric": {"service": "checkout-service"},
                            "value": [1762248600, "8"],
                        }
                    ],
                },
            },
        )

    client = PrometheusClient(
        HttpDataSourceConfig(url="http://prometheus.test", max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    response = client.query_range(_metric_request())
    assert response.summary["result_type"] == "vector"
    assert response.data[0]["samples"][0]["value"] == 8

    empty_client = PrometheusClient(
        HttpDataSourceConfig(url="http://prometheus.test", max_retries=0),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {"resultType": "matrix", "result": []},
                    },
                )
            )
        ),
    )
    empty = empty_client.query_range(_metric_request())
    assert empty.status == DataSourceStatus.NO_DATA


def test_prometheus_normalizes_scalar():
    client = PrometheusClient(
        HttpDataSourceConfig(url="http://prometheus.test", max_retries=0),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "scalar",
                            "result": [1762248600, "42.5"],
                        },
                    },
                )
            )
        ),
    )
    response = client.query_range(_metric_request())
    assert response.status == DataSourceStatus.SUCCESS
    assert response.summary["result_type"] == "scalar"
    assert response.data[0]["samples"][0]["value"] == 42.5


def test_prometheus_query_error_and_timeout_are_classified():
    error_client = PrometheusClient(
        HttpDataSourceConfig(url="http://prometheus.test", max_retries=0),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    json={
                        "status": "error",
                        "errorType": "bad_data",
                        "error": "invalid query",
                    },
                )
            )
        ),
    )
    error = error_client.query_range(_metric_request())
    assert error.status == DataSourceStatus.ERROR
    assert error.error_type == "bad_data"

    def timeout(_request):
        raise httpx.ReadTimeout("timed out")

    timeout_client = PrometheusClient(
        HttpDataSourceConfig(url="http://prometheus.test", max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(timeout)),
    )
    result = timeout_client.query_range(_metric_request())
    assert result.error_type == "timeout"


def test_elasticsearch_query_uses_scoped_filters_and_redacts():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "hits": {
                    "total": {"value": 1, "relation": "eq"},
                    "hits": [
                        {
                            "_source": {
                                "@timestamp": "2026-11-04T09:59:10Z",
                                "service": {"name": "checkout-service"},
                                "environment": "development",
                                "cluster": "local",
                                "log": {"level": "ERROR"},
                                "message": (
                                    "pool exhausted token=secret-demo-value "
                                    "phone=13800138000"
                                ),
                                "trace": {"id": "abc"},
                            }
                        }
                    ],
                }
            },
        )

    settings = load_data_source_settings()
    client = ElasticsearchClient(
        HttpDataSourceConfig(url="http://elk.test", max_retries=0),
        settings.elasticsearch,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    response = client.query_range(_log_request())

    filters = captured["query"]["bool"]["filter"]
    assert {"term": {"service.name": "checkout-service"}} in filters
    assert {"term": {"environment": "development"}} in filters
    assert {"term": {"log.level": "ERROR"}} in filters
    assert response.status == DataSourceStatus.SUCCESS
    assert response.data[0]["service"] == "checkout-service"
    assert response.data[0]["level"] == "ERROR"
    assert response.data[0]["trace_id"] == "abc"
    assert "secret-demo-value" not in response.data[0]["message"]
    assert "13800138000" not in response.data[0]["message"]
    assert "[REDACTED]" in response.data[0]["message"]


def test_elasticsearch_no_data_auth_and_truncation():
    no_data = ElasticsearchClient(
        HttpDataSourceConfig(url="http://elk.test", max_retries=0),
        load_data_source_settings().elasticsearch,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    json={"hits": {"total": {"value": 0}, "hits": []}},
                )
            )
        ),
    ).query_range(_log_request())
    assert no_data.status == DataSourceStatus.NO_DATA

    for status_code in (401, 403):
        auth_error = ElasticsearchClient(
            HttpDataSourceConfig(url="http://elk.test", max_retries=0),
            load_data_source_settings().elasticsearch,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _request, code=status_code: httpx.Response(
                        code,
                        json={"error": "denied"},
                    )
                )
            ),
        ).query_range(_log_request())
        assert auth_error.error_type == "auth_error"

    long_client = ElasticsearchClient(
        HttpDataSourceConfig(url="http://elk.test", max_retries=0),
        load_data_source_settings().elasticsearch,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    json={
                        "hits": {
                            "total": {"value": 1},
                            "hits": [
                                {
                                    "_source": {
                                        "@timestamp": "2026-11-04T09:59:10Z",
                                        "log": {"level": "ERROR"},
                                        "message": "x" * 500,
                                    }
                                }
                            ],
                        }
                    },
                )
            )
        ),
    )
    truncated = long_client.query_range(
        _log_request(max_characters=200)
    )
    assert truncated.truncated is True
    assert len(truncated.data[0]["message"]) == 200


def test_elasticsearch_retries_429_and_classifies_timeout(monkeypatch):
    monkeypatch.setattr("src.datasources.elasticsearch.time.sleep", lambda _s: None)
    calls = []

    def retry_handler(_request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": "busy"})
        return httpx.Response(
            200,
            json={"hits": {"total": {"value": 0}, "hits": []}},
        )

    retry_client = ElasticsearchClient(
        HttpDataSourceConfig(
            url="http://elk.test",
            max_retries=1,
            circuit_failure_threshold=5,
        ),
        load_data_source_settings().elasticsearch,
        http_client=httpx.Client(
            transport=httpx.MockTransport(retry_handler)
        ),
    )
    assert retry_client.query_range(_log_request()).status == DataSourceStatus.NO_DATA
    assert len(calls) == 2

    def timeout(_request):
        raise httpx.ReadTimeout("timed out")

    timeout_client = ElasticsearchClient(
        HttpDataSourceConfig(url="http://elk.test", max_retries=0),
        load_data_source_settings().elasticsearch,
        http_client=httpx.Client(
            transport=httpx.MockTransport(timeout)
        ),
    )
    assert timeout_client.query_range(_log_request()).error_type == "timeout"


def test_redact_log_text_handles_common_secrets():
    result = redact_log_text(
        "Authorization: Bearer abc.def password=p@ss cookie=session phone=13800138000"
    )
    assert "abc.def" not in result
    assert "p@ss" not in result
    assert "13800138000" not in result


class FakePrometheusClient:
    def __init__(self):
        self.request = None

    def query_range(self, request):
        self.request = request
        return DataSourceResponse(
            source="prometheus:default",
            query=request.query,
            time_range=request.time_range().to_json(),
            data=[{"metric": {"service": request.service}, "samples": []}],
            summary={"series_count": 1},
            trace_id=request.trace_id,
        )


class FakeElasticsearchClient:
    def __init__(self):
        self.request = None

    def query_range(self, request):
        self.request = request
        return DataSourceResponse(
            source="elasticsearch:default",
            query=request.text,
            time_range=request.time_range().to_json(),
            data=[{"message": "pool exhausted", "level": "ERROR"}],
            summary={"returned_hits": 1},
            trace_id=request.trace_id,
        )


def test_live_tools_use_context_and_scoped_clients(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    incident = _incident()

    metric_client = FakePrometheusClient()
    metric_tool = MetricQueryTool(
        incident,
        settings=settings,
        client=metric_client,
    )
    metric_result = metric_tool.run(
        '{"metric":"db_pool_active_connections"}'
    )
    assert "prometheus:default" in metric_result
    assert metric_client.request.service == "checkout-service"
    assert metric_client.request.environment == "development"

    log_client = FakeElasticsearchClient()
    log_tool = LogSearchTool(
        incident,
        settings=settings,
        client=log_client,
    )
    log_result = log_tool.run('{"text":"pool exhausted","level":"ERROR"}')
    assert "elasticsearch:default" in log_result
    assert log_client.request.service == "checkout-service"
    assert log_client.request.level == "ERROR"
    assert log_client.request.start < log_client.request.end


def test_live_metric_tool_rejects_service_scope_override(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    tool = MetricQueryTool(
        _incident(),
        settings=settings,
        client=FakePrometheusClient(),
    )

    result = tool.run(
        '{"service":"payment-service","metric":"db_pool_active_connections"}'
    )

    assert "error" in result.lower()
    assert tool.last_response.error_type == "mapping_error"


def test_live_metric_tool_rejects_unknown_metric_mapping(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    settings = load_data_source_settings()
    tool = MetricQueryTool(
        _incident(),
        settings=settings,
        client=FakePrometheusClient(),
    )

    result = tool.run('{"metric":"not_mapped_metric"}')

    assert "error" in result.lower()
    assert tool.last_response.error_type == "mapping_error"
    assert tool.last_response.status == DataSourceStatus.ERROR
