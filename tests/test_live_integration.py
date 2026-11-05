import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.agents import pipeline
from src.datasources.config import (
    HttpDataSourceConfig,
    load_data_source_settings,
)
from src.datasources.contracts import (
    DataSourceStatus,
    LogQueryRequest,
    MetricQueryRequest,
)
from src.datasources.elasticsearch import ElasticsearchClient
from src.datasources.prometheus import PrometheusClient


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="set RUN_INTEGRATION_TESTS=1 after starting local data sources",
    ),
]


def _index_recent_checkout_log():
    url = os.getenv("ELK_URL", "http://localhost:9201").rstrip("/")
    now = datetime.now(timezone.utc)
    response = httpx.put(
        f"{url}/sre-logs-000001/_doc/integration-checkout",
        params={"refresh": "true"},
        json={
            "@timestamp": (now - timedelta(seconds=30)).isoformat(),
            "service": {"name": "checkout-service"},
            "environment": "development",
            "cluster": "local",
            "kubernetes": {
                "namespace": "checkout",
                "pod": {"name": "checkout-integration"},
                "container": {"name": "checkout-service"},
            },
            "log": {"level": "ERROR"},
            "message": "DB connection pool exhausted during integration test",
            "trace": {"id": "trace-integration-elasticsearch"},
            "host": {"name": "checkout-integration"},
        },
        timeout=10,
    )
    response.raise_for_status()


def test_real_prometheus_query_range():
    now = datetime.now(timezone.utc)
    client = PrometheusClient(
        HttpDataSourceConfig(
            url=os.getenv("PROMETHEUS_URL", "http://localhost:9090"),
            timeout_seconds=10,
            max_retries=0,
        ),
    )
    response = client.query_range(
        MetricQueryRequest(
            service="checkout-service",
            environment="development",
            cluster="local",
            start=now - timedelta(minutes=5),
            end=now,
            trace_id="trace-integration-prometheus",
            metric="db_pool_active_connections",
            query=(
                'db_pool_active_connections{service="checkout-service",'
                'environment="development",cluster="local"}'
            ),
            step_seconds=15,
            max_points=30,
            max_series=5,
            max_results=5,
        )
    )

    assert response.status == DataSourceStatus.SUCCESS
    assert response.summary["series_count"] >= 1


def test_real_elasticsearch_log_search():
    _index_recent_checkout_log()
    settings = load_data_source_settings()
    now = datetime.now(timezone.utc)
    client = ElasticsearchClient(
        HttpDataSourceConfig(
            url=os.getenv("ELK_URL", "http://localhost:9201"),
            timeout_seconds=10,
            max_retries=0,
        ),
        settings.elasticsearch,
    )
    response = client.query_range(
        LogQueryRequest(
            service="checkout-service",
            environment="development",
            cluster="local",
            namespace="checkout",
            start=now - timedelta(minutes=10),
            end=now + timedelta(minutes=1),
            trace_id="trace-integration-elasticsearch",
            text="pool exhausted",
            level="ERROR",
            max_results=10,
            max_characters=4000,
        )
    )

    assert response.status == DataSourceStatus.SUCCESS
    assert response.data[0]["service"] == "checkout-service"
    assert "pool exhausted" in response.data[0]["message"].lower()


def test_live_pipeline_collects_prometheus_and_elk_evidence(monkeypatch):
    _index_recent_checkout_log()
    monkeypatch.setenv("DATA_SOURCE_MODE", "live")
    now = datetime.now(timezone.utc)
    incident = {
        "incident_id": "live-integration",
        "service": "checkout-service",
        "environment": "development",
        "cluster": "local",
        "namespace": "checkout",
        "severity": "P1",
        "alertname": "DBConnectionPoolSaturation",
        "trace_id": "trace-live-pipeline",
        "labels": {
            "alertname": "DBConnectionPoolSaturation",
            "service": "checkout-service",
            "environment": "development",
            "cluster": "local",
            "metric": "db_pool_active_connections",
        },
        "alert": {
            "metric": "db_pool_active_connections",
            "value": 10,
            "threshold": 8,
            "unit": "connections",
            "timestamp": (now - timedelta(minutes=2)).isoformat(),
            "description": "Database pool saturation",
        },
        "logs": [],
        "metrics": {},
    }

    class FakeLLM:
        def __init__(self, **_kwargs):
            self.responses = iter(
                [
                    """```python
[
  {"tool": "log_search", "query": "{\\"text\\":\\"pool exhausted\\",\\"level\\":\\"ERROR\\"}", "reason": "query logs"},
  {"tool": "metric_query", "query": "{\\"metric\\":\\"db_pool_active_connections\\"}", "reason": "query metrics"}
]
```""",
                    "Thought: inspect logs\nAction: log_search["
                    '{"text":"pool exhausted","level":"ERROR"}]',
                    "Thought: inspect metrics\nAction: metric_query["
                    '{"metric":"db_pool_active_connections"}]',
                    "Thought: evidence is sufficient\nAction: Finish["
                    "Database connection pool saturation confirmed by logs and metric]",
                    "draft postmortem",
                    '{"score": 9, "issues": [], "suggestions": []}',
                ]
            )

        def think(self, messages, temperature=0):
            return next(self.responses)

    monkeypatch.setattr(pipeline, "HelloAgentsLLM", FakeLLM)

    result = pipeline.run_pipeline(
        "live-integration",
        verbose=False,
        incident=incident,
    )

    assert result["trace_id"] == "trace-live-pipeline"
    assert len(result["findings"]["evidence"]) == 2
    assert result["findings"]["tool_errors"] == []
    assert {
        item["source"] for item in result["findings"]["evidence"]
    } == {"elasticsearch:default", "prometheus:default"}
    assert result["report"] == "draft postmortem"
