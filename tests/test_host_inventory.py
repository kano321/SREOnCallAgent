"""Unit tests for the read-only host inventory textfile collector."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

COLLECTOR_PATH = Path(__file__).resolve().parents[1] / "docker" / "host_inventory" / "collector.py"
spec = importlib.util.spec_from_file_location("host_inventory_collector", COLLECTOR_PATH)
collector = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(collector)


TCP_TEXT = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:1F40 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 100
   1: 0100007F:2382 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 101
   2: 00000000:1F41 0100007F:C000 01 00000000:00000000 00:00000000 00000000     0        0 102
"""

TCP6_TEXT = """  sl  local_address                         remote_address                  st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 103
"""


def _make_proc_root(tmp_path: Path, stat_lines: list[str] | None = None) -> Path:
    net = tmp_path / "net"
    net.mkdir(parents=True, exist_ok=True)
    (net / "tcp").write_text(TCP_TEXT, encoding="utf-8")
    (net / "tcp6").write_text(TCP6_TEXT, encoding="utf-8")
    (tmp_path / "meminfo").write_text("MemTotal:       16384000 kB\n", encoding="utf-8")
    for pid, line in enumerate(stat_lines or [], start=1000):
        proc = tmp_path / str(pid)
        proc.mkdir()
        (proc / "stat").write_text(line, encoding="utf-8")
    return tmp_path


def test_parse_listen_ports_decodes_ipv4_ipv6_and_skips_non_listen(tmp_path):
    proc_root = _make_proc_root(tmp_path)
    ports = collector.parse_listen_ports(proc_root, 20)

    assert {item["port"] for item in ports} == {"8000", "8080", "9090"}
    assert {"proto": "tcp", "addr": "0.0.0.0", "port": "8000"} in ports
    assert any(item["proto"] == "tcp6" and item["port"] == "8080" for item in ports)


def test_parse_listen_ports_respects_limit(tmp_path):
    proc_root = _make_proc_root(tmp_path)
    assert len(collector.parse_listen_ports(proc_root, 2)) == 2


def test_parse_top_processes_computes_usage_and_skips_zombies(tmp_path):
    stat_lines = [
        "1000 (python3) S 1 1000 1000 0 -1 4194304 500 0 0 0 200 100 0 0 20 0 1 0 1000 40960 409600",
        "1001 (java) S 1 1001 1001 0 -1 4194304 100 0 0 0 40 20 0 0 20 0 4 0 2000 102400 1024000",
        "1002 (defunct) Z 1 1002 1002 0 -1 4194304 0 0 0 0 9000 9000 0 0 20 0 1 0 1000 0 0",
    ]
    proc_root = _make_proc_root(tmp_path, stat_lines)
    first = collector.parse_top_processes(proc_root, 10, prev_cpu={}, interval_seconds=10.0)
    assert [item["comm"] for item in first] == ["python3", "java"]
    assert first[0]["cpu_percent"] > first[1]["cpu_percent"] > 0

    delta = collector.parse_top_processes(
        proc_root, 10, prev_cpu={1000: 0, 1001: 0}, interval_seconds=10.0
    )
    assert [item["comm"] for item in delta] == ["python3", "java"]
    assert delta[0]["cpu_percent"] == 30.0
    assert delta[0]["mem_percent"] == 10.0
    assert delta[1]["cpu_percent"] == 6.0
    assert delta[1]["mem_percent"] == 25.0


def test_render_textfile_escapes_labels_and_omits_cmdline():
    content = collector.render_textfile(
        [{"proto": "tcp", "addr": "0.0.0.0", "port": "8000"}],
        [{"pid": 42, "comm": 'we"ird\\name', "cpu_percent": 12.5, "mem_percent": 3.2}],
    )

    assert "node_listening_port" in content
    assert 'port="8000"' in content
    assert 'comm="we\\"ird\\\\name"' in content
    assert 'cpu_percent="12.5"' in content
    assert "cmdline" not in content


def test_collect_once_writes_atomic_textfile(tmp_path):
    proc = _make_proc_root(
        tmp_path / "proc",
        ["1000 (python3) S 1 1 1 0 -1 0 0 0 0 0 10 0 0 20 0 1 0 1 1000 40960 409600"],
    )
    out_dir = tmp_path / "textfile"
    content = collector.collect_once(proc, out_dir, 20, 10)

    target = out_dir / collector.OUTPUT_FILENAME
    assert target.exists()
    assert target.read_text(encoding="utf-8") == content
    assert 'port="8000"' in content
    assert 'comm="python3"' in content
    assert not list(out_dir.glob("*.tmp"))
