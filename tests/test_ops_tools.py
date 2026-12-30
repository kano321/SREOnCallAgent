"""Unit tests for host_check and network_diag tools (sample/live, allowlists, safety)."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.datasources.config import load_data_source_settings
from src.datasources.contracts import DataSourceResponse, DataSourceStatus
from src.tools.host_check_tool import HostCheckTool
from src.tools.network_diag_tool import NetworkDiagTool


def _make_incident(**overrides):
    incident = {
        "incident_id": "INC-TEST-HOST",
        "service": "checkout-service",
        "environment": "development",
        "cluster": "local",
        "severity": "P2",
        "trace_id": "trace-ops-001",
        "labels": {
            "service": "checkout-service",
            "environment": "development",
            "cluster": "local",
            "metric": "http_request_duration_p99",
        },
        "alert": {
            "name": "HighLatency",
            "description": "High latency alert",
            "metric": "http_request_duration_p99",
            "timestamp": "2026-12-29T08:00:00Z",
        },
    }
    incident.update(overrides)
    return incident


def _settings(mode: str):
    settings = load_data_source_settings()
    settings.mode = mode
    return settings


class FakePrometheusClient:
    def __init__(self, response: DataSourceResponse):
        self.response = response
        self.requests = []

    def query_range(self, request):
        self.requests.append(request)
        return self.response


# ---------------------------------------------------------------------------
# HostCheckTool tests
# ---------------------------------------------------------------------------


def test_host_check_sample_returns_fixture_data():
    tool = HostCheckTool(_make_incident(), settings=_settings("sample"))

    output = tool.run('{"check":"disk_usage"}')

    assert "[success]" in output
    assert "trace_id=trace-ops-001" in output
    assert tool.last_response is not None
    assert tool.last_response.status == DataSourceStatus.SUCCESS
    assert tool.last_response.source == "sample:host_check"
    assert tool.last_response.data[0]["result"]["mounts"][0]["usage_percent"] == 92.4


def test_host_check_sample_rejects_unknown_check():
    tool = HostCheckTool(_make_incident(), settings=_settings("sample"))

    output = tool.run('{"check":"arbitrary_cmd"}')

    assert "[error]" in output
    assert tool.last_response is not None
    assert tool.last_response.status == DataSourceStatus.ERROR
    assert tool.last_response.error_type == "validation_error"


@pytest.mark.parametrize(
    "payload",
    [
        '{"check":"cpu_load","query":"up"}',
        '{"check":"cpu_load","promql":"node_load1"}',
        '{"check":"cpu_load","cmd":"uname -a"}',
        '{"check":"cpu_load","path":"/etc/passwd"}',
        '{"check":"cpu_load","ssh_host":"10.0.0.1"}',
    ],
)
def test_host_check_rejects_forbidden_parameters(payload):
    tool = HostCheckTool(_make_incident(), settings=_settings("sample"))

    output = tool.run(payload)

    assert "[error]" in output
    assert tool.last_response is not None
    assert tool.last_response.status == DataSourceStatus.ERROR


def test_host_check_live_queries_host_template_without_service_label():
    expected = DataSourceResponse(
        source="prometheus:default",
        query='node_load1{job="node-exporter"}',
        time_range={"start": "2026-12-29T07:30:00+00:00", "end": "2026-12-29T08:05:00+00:00"},
        data=[{"metric": {"job": "node-exporter", "instance": "node-exporter:9100"}, "samples": [{"timestamp": "2026-12-29T08:00:00+00:00", "value": 1.25}]}],
        summary={"series_count": 1, "sample_count": 1},
        trace_id="trace-ops-001",
        status=DataSourceStatus.SUCCESS,
    )
    client = FakePrometheusClient(expected)
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=client)

    output = tool.run('{"check":"cpu_load","instance":"node-exporter:9100"}')

    assert "[success]" in output
    assert len(client.requests) == 1
    sent = client.requests[0]
    assert 'job="node-exporter"' in sent.query
    assert 'instance="node-exporter:9100"' in sent.query
    assert "service=" not in sent.query
    assert sent.service == "checkout-service"
    assert sent.trace_id == "trace-ops-001"


def test_host_check_live_rejects_context_override():
    client = FakePrometheusClient(
        DataSourceResponse(
            source="prometheus:default",
            query="noop",
            time_range={"start": "", "end": ""},
            data=[],
            summary={},
            trace_id="trace-ops-001",
            status=DataSourceStatus.NO_DATA,
        )
    )
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=client)

    output = tool.run('{"check":"cpu_load","service":"other-service"}')

    assert "[error]" in output
    assert "cannot change the incident service" in output
    assert client.requests == []


def test_host_check_live_enforces_instance_allowlist(monkeypatch):
    monkeypatch.setenv("HOST_CHECK_ALLOWED_INSTANCES", "node-exporter:9100")
    client = FakePrometheusClient(
        DataSourceResponse(
            source="prometheus:default",
            query="noop",
            time_range={"start": "", "end": ""},
            data=[],
            summary={},
            trace_id="trace-ops-001",
            status=DataSourceStatus.NO_DATA,
        )
    )
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=client)

    output = tool.run('{"check":"cpu_load","instance":"evil-host:9100"}')

    assert "[error]" in output
    assert "HOST_CHECK_ALLOWED_INSTANCES" in output
    assert client.requests == []


def test_host_check_live_no_data_does_not_fallback_to_fixture():
    empty = DataSourceResponse(
        source="prometheus:default",
        query='node_load1{job="node-exporter"}',
        time_range={"start": "2026-12-29T07:30:00+00:00", "end": "2026-12-29T08:05:00+00:00"},
        data=[],
        summary={"series_count": 0, "sample_count": 0},
        trace_id="trace-ops-001",
        status=DataSourceStatus.NO_DATA,
    )
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=FakePrometheusClient(empty))

    output = tool.run('{"check":"cpu_load"}')

    assert "[no_data]" in output
    assert "node-exporter" in output
    assert "demo-node-01" not in output


def test_host_check_respects_output_character_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_CHECK_MAX_CHARACTERS", "250")
    fixture = tmp_path / "host_snapshot.json"
    fixture.write_text(
        json.dumps(
            {
                "host": "big-node",
                "checks": {"disk_usage": {"summary": "x" * 2000}},
            }
        ),
        encoding="utf-8",
    )
    tool = HostCheckTool(_make_incident(), settings=_settings("sample"), fixture_path=fixture)

    output = tool.run('{"check":"disk_usage"}')

    assert len(output) < 800
    assert tool.last_response is not None
    assert tool.last_response.truncated is True


# ---------------------------------------------------------------------------
# NetworkDiagTool tests
# ---------------------------------------------------------------------------


def test_network_diag_sample_returns_fixture_data():
    tool = NetworkDiagTool(_make_incident(), settings=_settings("sample"))

    output = tool.run('{"action":"tcp_connect","target":"prometheus","port":9090}')

    assert "[success]" in output
    assert "trace_id=trace-ops-001" in output
    assert tool.last_response is not None
    assert tool.last_response.status == DataSourceStatus.SUCCESS
    assert tool.last_response.data[0]["result"]["reachable"] is True


def test_network_diag_rejects_disallowed_target_and_port():
    tool = NetworkDiagTool(_make_incident(), settings=_settings("live"))

    out_host = tool.run('{"action":"tcp_connect","target":"8.8.8.8","port":443}')
    assert "[error]" in out_host
    assert tool.last_response.error_type == "allowlist_denied"

    out_port = tool.run('{"action":"tcp_connect","target":"localhost","port":22}')
    assert "[error]" in out_port
    assert tool.last_response.error_type == "allowlist_denied"


def test_network_diag_rejects_shell_or_bpf_parameters():
    tool = NetworkDiagTool(_make_incident(), settings=_settings("sample"))

    output = tool.run('{"action":"dns_lookup","cmd":"ping 127.0.0.1"}')

    assert "[error]" in output
    assert tool.last_response.error_type == "validation_error"


def test_network_diag_live_blocks_dns_rebinding(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    tool = NetworkDiagTool(_make_incident(), settings=_settings("live"))

    output = tool.run('{"action":"dns_lookup","target":"prometheus"}')

    assert "[error]" in output
    assert tool.last_response.error_type == "dns_rebinding_blocked"


def test_network_diag_live_tcp_connect_success_and_timeout(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0))
        ],
    )

    class DummyConn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None: DummyConn())
    tool = NetworkDiagTool(_make_incident(), settings=_settings("live"))

    output = tool.run('{"action":"tcp_connect","target":"localhost","port":9090}')
    assert "[success]" in output
    assert tool.last_response.data[0]["latency_ms"] >= 0

    def raise_timeout(addr, timeout=None):
        raise socket.timeout("timed out")

    monkeypatch.setattr(socket, "create_connection", raise_timeout)
    out_timeout = tool.run('{"action":"tcp_connect","target":"localhost","port":9090}')
    assert "[error]" in out_timeout
    assert tool.last_response.error_type == "timeout"


def test_network_diag_live_reads_proc_net_files(tmp_path):
    route_file = tmp_path / "route"
    route_file.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "eth0\t00000000\t01001CAC\t0003\t0\t0\t0\t00000000\n",
        encoding="utf-8",
    )
    tcp_file = tmp_path / "tcp"
    tcp_file.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        "   0: 00000000:1F40 00000000:0000 0A 00000000:00000000\n",
        encoding="utf-8",
    )
    tool = NetworkDiagTool(_make_incident(), settings=_settings("live"), proc_net_dir=tmp_path)

    out_routes = tool.run('{"action":"routes"}')
    assert "[success]" in out_routes
    assert tool.last_response.data[0]["gateway"] == "172.28.0.1"

    out_ports = tool.run('{"action":"listening_ports"}')
    assert "[success]" in out_ports
    assert tool.last_response.data[0]["port"] == 8000


def test_network_diag_live_missing_proc_net_returns_no_data(tmp_path):
    tool = NetworkDiagTool(_make_incident(), settings=_settings("live"), proc_net_dir=tmp_path)

    output = tool.run('{"action":"routes"}')

    assert "[no_data]" in output
    assert tool.last_response.status == DataSourceStatus.NO_DATA


@pytest.mark.parametrize(
    "check,metric,expected_max_series",
    [
        ("listening_ports", "node_listening_port", 50),
        ("processes", "node_process_info", 10),
    ],
)
def test_host_check_live_inventory_queries_textfile_metrics(check, metric, expected_max_series):
    expected = DataSourceResponse(
        source="prometheus:default",
        query=f'{metric}{{job="node-exporter"}}',
        time_range={"start": "2026-12-29T07:30:00+00:00", "end": "2026-12-29T08:05:00+00:00"},
        data=[
            {
                "metric": {"job": "node-exporter", "port": "8000", "comm": "python3"},
                "samples": [{"timestamp": "2026-12-29T08:00:00+00:00", "value": 1}],
            }
        ],
        summary={"series_count": 1, "sample_count": 1},
        trace_id="trace-ops-001",
        status=DataSourceStatus.SUCCESS,
    )
    client = FakePrometheusClient(expected)
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=client)

    output = tool.run(json.dumps({"check": check}))

    assert "[success]" in output
    assert metric in client.requests[0].query
    assert "service=" not in client.requests[0].query
    assert client.requests[0].max_series == expected_max_series
    assert "8000" in output and "python3" in output


def test_host_check_live_processes_caps_series_points_and_characters():
    expected = DataSourceResponse(
        source="prometheus:default",
        query='node_process_info{job="node-exporter"}',
        time_range={"start": "2026-12-29T07:30:00+00:00", "end": "2026-12-29T08:05:00+00:00"},
        data=[
            {
                "metric": {"job": "node-exporter", "comm": f"proc-{i}", "pid": str(i)},
                "samples": [{"timestamp": "2026-12-29T08:00:00+00:00", "value": 1}],
            }
            for i in range(60)
        ],
        summary={"series_count": 60, "sample_count": 60, "series": [{"points": 1}] * 60},
        trace_id="trace-ops-001",
        status=DataSourceStatus.SUCCESS,
    )
    client = FakePrometheusClient(expected)
    tool = HostCheckTool(_make_incident(), settings=_settings("live"), client=client)

    output = tool.run('{"check":"processes","max_series":50,"max_points":120}')

    sent = client.requests[0]
    assert sent.max_series == 10
    assert sent.max_points == 30
    assert len(output) <= 4000
    assert "additional records omitted" in output
