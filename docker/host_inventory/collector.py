"""Read-only host inventory collector for node_exporter textfile collector.

Reads host-level ``/proc`` snapshots (bind-mounted from the host root) and writes
two low-cardinality Prometheus metric families:

- ``node_listening_port{addr,port,proto} 1`` — TCP LISTEN sockets
- ``node_process_info{comm,pid,cpu_percent,mem_percent} 1`` — top CPU processes

Uses Python standard library only. Never executes shell commands, never opens
network connections, never writes outside ``TEXTILE_DIR``, and never exposes
full command lines (which could leak secrets via labels).
"""

from __future__ import annotations

import os
import socket
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_PROC_ROOT = "/host/proc"
DEFAULT_TEXTILE_DIR = "/textfile"
DEFAULT_MAX_PORTS = 20
DEFAULT_MAX_PROCESSES = 10
DEFAULT_INTERVAL_SECONDS = 30
OUTPUT_FILENAME = "host_inventory.prom"


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _safe_comm(value: str) -> str:
    cleaned = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in value)
    return cleaned[:40] or "unknown"


def _decode_ipv4(hex_ip: str) -> str:
    raw = bytes.fromhex(hex_ip)
    return ".".join(str(byte) for byte in reversed(raw))


def _decode_ipv6(hex_ip: str) -> str:
    raw = bytes.fromhex(hex_ip)
    if len(raw) != 16:
        return hex_ip
    reordered = b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4))
    return socket.inet_ntop(socket.AF_INET6, reordered)


def parse_listen_ports(proc_root: Path, max_ports: int) -> List[Dict[str, str]]:
    """Parse TCP LISTEN sockets from ``/proc/net/tcp`` and ``/proc/net/tcp6``."""
    found: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for proto, filename, decoder in (
        ("tcp", "net/tcp", _decode_ipv4),
        ("tcp6", "net/tcp6", _decode_ipv6),
    ):
        path = proc_root / filename
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < 4 or fields[3] != "0A":  # 0A = TCP_LISTEN
                continue
            try:
                hex_addr, hex_port = fields[1].split(":")
                port = int(hex_port, 16)
                addr = decoder(hex_addr)
            except (ValueError, OSError):
                continue
            key = (proto, addr, str(port))
            found[key] = {"proto": proto, "addr": addr, "port": str(port)}

    ports = sorted(found.values(), key=lambda item: (int(item["port"]), item["proto"], item["addr"]))
    return ports[:max_ports]


def _total_memory_bytes(proc_root: Path) -> int:
    try:
        for line in (proc_root / "meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _clock_ticks() -> int:
    sysconf = getattr(os, "sysconf", None)
    if sysconf is not None:
        try:
            return int(sysconf("SC_CLK_TCK"))
        except (AttributeError, ValueError, OSError):
            pass
    return 100


def _parse_stat_line(line: str) -> Optional[Tuple[int, str, str, int, int]]:
    if ") " not in line:
        return None
    head, rest = line.rsplit(") ", 1)
    if "(" not in head:
        return None
    try:
        pid = int(head.split("(", 1)[0].strip())
        comm = head.split("(", 1)[1]
        fields = rest.split()
        state = fields[0]
        utime = int(fields[11])
        stime = int(fields[12])
        rss_pages = int(fields[21])
    except (ValueError, IndexError):
        return None
    return pid, comm, state, utime + stime, rss_pages


def parse_top_processes(
    proc_root: Path,
    max_processes: int,
    prev_cpu: Optional[Dict[int, int]] = None,
    interval_seconds: float = 1.0,
) -> List[Dict[str, object]]:
    """Return top CPU processes with pid, comm, cpu_percent and mem_percent."""
    prev_cpu = prev_cpu or {}
    total_mem = _total_memory_bytes(proc_root)
    clk_tck = _clock_ticks()
    page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    interval = max(0.1, interval_seconds)

    raw: List[Tuple[int, str, str, int, int]] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            line = (entry / "stat").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        parsed = _parse_stat_line(line)
        if parsed is not None and parsed[2] not in ("Z", "X"):
            raw.append(parsed)

    # First collection has no previous snapshot: approximate CPU share from
    # cumulative ticks so the initial textfile is not all zeros.
    total_ticks = sum(item[3] for item in raw) or 1
    processes: List[Dict[str, object]] = []
    for pid, comm, _state, cpu_ticks, rss_pages in raw:
        if prev_cpu:
            delta = max(0, cpu_ticks - prev_cpu.get(pid, cpu_ticks))
            cpu_percent = round(min(100.0, delta / (clk_tck * interval) * 100.0), 1)
        else:
            cpu_percent = round(min(100.0, cpu_ticks / total_ticks * 100.0), 1)
        mem_percent = (
            round(min(100.0, rss_pages * page_size / total_mem * 100.0), 1) if total_mem else 0.0
        )
        processes.append(
            {
                "pid": pid,
                "comm": _safe_comm(comm),
                "cpu_percent": cpu_percent,
                "mem_percent": mem_percent,
                "cpu_ticks": cpu_ticks,
            }
        )

    processes.sort(key=lambda item: (float(item["cpu_percent"]), float(item["mem_percent"])), reverse=True)
    return processes[:max_processes]


def render_textfile(ports: List[Dict[str, str]], processes: List[Dict[str, object]]) -> str:
    """Render Prometheus textfile exposition format."""
    lines = [
        "# HELP node_listening_port Host TCP listening port (1 = listening).",
        "# TYPE node_listening_port gauge",
    ]
    for item in ports:
        lines.append(
            'node_listening_port{{addr="{addr}",port="{port}",proto="{proto}"}} 1'.format(
                addr=_escape_label(item["addr"]),
                port=_escape_label(item["port"]),
                proto=_escape_label(item["proto"]),
            )
        )
    lines.extend(
        [
            "# HELP node_process_info Top host process snapshot (1 = present).",
            "# TYPE node_process_info gauge",
        ]
    )
    for item in processes:
        lines.append(
            'node_process_info{{comm="{comm}",cpu_percent="{cpu}",mem_percent="{mem}",pid="{pid}"}} 1'.format(
                comm=_escape_label(str(item["comm"])),
                cpu=_escape_label(str(item["cpu_percent"])),
                mem=_escape_label(str(item["mem_percent"])),
                pid=_escape_label(str(item["pid"])),
            )
        )
    return "\n".join(lines) + "\n"


def write_textfile(content: str, directory: Path) -> Path:
    """Atomically write the textfile so node_exporter never reads a partial file."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / OUTPUT_FILENAME
    temp = directory / f".{OUTPUT_FILENAME}.{os.getpid()}.tmp"
    temp.write_text(content, encoding="utf-8")
    os.replace(temp, target)
    return target


def collect_once(proc_root: Path, directory: Path, max_ports: int, max_processes: int) -> str:
    ports = parse_listen_ports(proc_root, max_ports)
    processes = parse_top_processes(proc_root, max_processes)
    content = render_textfile(ports, processes)
    write_textfile(content, directory)
    return content


def main() -> None:
    proc_root = Path(os.getenv("HOST_PROC_ROOT", DEFAULT_PROC_ROOT))
    directory = Path(os.getenv("TEXTILE_DIR", DEFAULT_TEXTILE_DIR))
    max_ports = _int_env("HOST_INVENTORY_MAX_PORTS", DEFAULT_MAX_PORTS, 1, 100)
    max_processes = _int_env("HOST_INVENTORY_MAX_PROCESSES", DEFAULT_MAX_PROCESSES, 1, 50)
    interval = _int_env("HOST_INVENTORY_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 5, 300)

    if os.getenv("HOST_INVENTORY_ONCE") == "1":
        print(collect_once(proc_root, directory, max_ports, max_processes), end="")
        return

    prev_cpu: Dict[int, int] = {}
    last = time.monotonic()
    while True:
        now = time.monotonic()
        elapsed = max(0.1, now - last)
        ports = parse_listen_ports(proc_root, max_ports)
        processes = parse_top_processes(proc_root, max_processes, prev_cpu, elapsed)
        prev_cpu = {int(item["pid"]): int(item["cpu_ticks"]) for item in processes}
        write_textfile(render_textfile(ports, processes), directory)
        last = now
        time.sleep(interval)


if __name__ == "__main__":
    main()
