"""Bounded, stdlib-only network diagnostics tool (sample fixture or live).

Default app container is `python:3.12-slim` running as non-root `USER app`
without `iputils-ping`, `iproute2`, `traceroute`, `NET_RAW`, or `NET_ADMIN`.
Live mode therefore uses only Python stdlib:
- `dns_lookup`: `socket.getaddrinfo`
- `tcp_connect`: `socket.create_connection` with timeout & latency measurement
- `routes`: read-only parse of `/proc/net/route`
- `listening_ports`: read-only parse of `/proc/net/tcp`

ICMP ping, traceroute hops, and tcpdump live strictly in the optional `netlab`
compose profile (`docker/netlab/compose.yml`).
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.datasources.config import (
    DataSourceSettings,
    PROJECT_ROOT,
    load_data_source_settings,
)
from src.datasources.contracts import DataSourceResponse, DataSourceStatus
from src.datasources.query import parse_tool_query

ALLOWED_ACTIONS = (
    "dns_lookup",
    "tcp_connect",
    "routes",
    "listening_ports",
)

ALLOWED_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "app",
        "prometheus",
        "elasticsearch",
        "demo-exporter",
        "alertmanager",
        "mysql",
        "kibana",
        "grafana",
        "node-exporter",
    }
)

ALLOWED_PORTS = frozenset({80, 443, 3000, 3306, 5601, 8000, 8001, 9090, 9093, 9100, 9200, 9201})

DEFAULT_ALLOWED_CIDRS = ("127.0.0.0/8", "::1/128", "172.28.0.0/16")
DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_MAX_CHARACTERS = 12000
DEFAULT_FIXTURE_PATH = PROJECT_ROOT / "data" / "fixtures" / "network_diag.json"


def _allowed_networks() -> List[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("NETWORK_DIAG_ALLOWED_CIDRS", "").strip()
    cidrs = [c.strip() for c in raw.split(",") if c.strip()] if raw else list(DEFAULT_ALLOWED_CIDRS)
    networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for cidr in cidrs:
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return networks


def _is_ip_allowed(ip_str: str, networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _is_host_allowed(target: str, networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> bool:
    if target in ALLOWED_HOSTS:
        return True
    return _is_ip_allowed(target, networks)


def _timeout_seconds(requested: Any = None) -> float:
    base = DEFAULT_TIMEOUT_SECONDS
    try:
        if requested not in (None, ""):
            base = float(requested)
        else:
            env_val = os.getenv("NETWORK_DIAG_TIMEOUT_SECONDS", "").strip()
            if env_val:
                base = float(env_val)
    except (TypeError, ValueError):
        base = DEFAULT_TIMEOUT_SECONDS
    return max(0.1, min(base, 10.0))


def _max_characters() -> int:
    try:
        value = int(os.getenv("NETWORK_DIAG_MAX_CHARACTERS", str(DEFAULT_MAX_CHARACTERS)))
        return max(200, min(value, 100000))
    except ValueError:
        return DEFAULT_MAX_CHARACTERS


def _hex_to_ipv4(hex_ip: str) -> str:
    return socket.inet_ntoa(struct.pack("<L", int(hex_ip, 16)))


class NetworkDiagTool:
    """
    Bounded network connectivity and latency diagnostics tool.

    Strictly enforces host/IP/port allowlists (including post-DNS-resolution IP
    checks to mitigate DNS rebinding), timeouts, and output character limits.
    """

    name = "network_diag"
    description = (
        "Run bounded read-only network diagnostics. Allowed actions: "
        + ", ".join(ALLOWED_ACTIONS)
        + '. Input should be JSON such as {"action":"tcp_connect","target":"prometheus","port":9090} '
        'or {"action":"dns_lookup","target":"prometheus"} or {"action":"routes"}. '
        "ICMP ping, traceroute, and tcpdump are NOT available in the default container (use netlab profile). "
        "No arbitrary hosts, ports, shell commands, or packet filters are allowed."
    )

    def __init__(
        self,
        incident_data: Dict[str, Any],
        *,
        settings: Optional[DataSourceSettings] = None,
        fixture_path: Optional[Path] = None,
        proc_net_dir: Optional[Path] = None,
    ):
        self.incident = incident_data
        self.settings = settings or load_data_source_settings()
        self._fixture_path = fixture_path or DEFAULT_FIXTURE_PATH
        self._proc_net_dir = proc_net_dir or Path("/proc/net")
        self.last_response: Optional[DataSourceResponse] = None

    def run(self, raw_query: str) -> str:
        if self.settings.mode == "live":
            return self._run_live(raw_query)
        return self._run_sample(raw_query)

    def _run_sample(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
        trace_id = str(self.incident.get("trace_id") or "sample")
        max_chars = _max_characters()

        forbidden_msg = self._reject_forbidden_fields(payload)
        if forbidden_msg:
            response = DataSourceResponse.error(
                source="sample:network_diag",
                query=plain_query,
                request=None,
                error_type="validation_error",
                message=forbidden_msg,
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        action = str(payload.get("action") or plain_query).strip().lower()
        if action not in ALLOWED_ACTIONS:
            response = DataSourceResponse.error(
                source="sample:network_diag",
                query=plain_query,
                request=None,
                error_type="validation_error",
                message=(
                    f"Unsupported network_diag action '{action}'. "
                    f"Allowed actions: {', '.join(ALLOWED_ACTIONS)}"
                ),
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        try:
            fixture = json.loads(self._fixture_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            response = DataSourceResponse.error(
                source="sample:network_diag",
                query=action,
                request=None,
                error_type="fixture_error",
                message=f"Failed to read network_diag fixture: {exc}",
                trace_id=trace_id,
            )
            self.last_response = response
            return response.render_text(max_characters=max_chars)

        entry = (fixture.get("actions") or {}).get(action)
        alert = self.incident.get("alert") or {}
        timestamp = self._sample_timestamp(alert.get("timestamp") or fixture.get("collected_at"))
        time_range = {
            "start": (timestamp - timedelta(minutes=1)).isoformat(),
            "end": timestamp.isoformat(),
        }

        if not entry:
            response = DataSourceResponse(
                source="sample:network_diag",
                query=action,
                time_range=time_range,
                data=[],
                summary={"message": f"No fixture data for action '{action}'"},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
            )
        else:
            response = DataSourceResponse(
                source="sample:network_diag",
                query=action,
                time_range=time_range,
                data=[{"action": action, "result": entry}],
                summary={"action": action, "message": entry.get("summary", "")},
                trace_id=trace_id,
                status=DataSourceStatus.SUCCESS,
            )

        self.last_response = response
        return response.render_text(max_characters=max_chars)

    def _run_live(self, raw_query: str) -> str:
        payload, plain_query = parse_tool_query(raw_query)
        trace_id = str(self.incident.get("trace_id") or "")
        max_chars = _max_characters()
        started = time.perf_counter()

        forbidden_msg = self._reject_forbidden_fields(payload)
        if forbidden_msg:
            return self._finish_error(plain_query, "validation_error", forbidden_msg, trace_id, started, max_chars)

        action = str(payload.get("action") or plain_query).strip().lower()
        if action not in ALLOWED_ACTIONS:
            return self._finish_error(
                plain_query,
                "validation_error",
                f"Unsupported network_diag action '{action}'. Allowed actions: {', '.join(ALLOWED_ACTIONS)}",
                trace_id,
                started,
                max_chars,
            )

        timeout = _timeout_seconds(payload.get("timeout_seconds"))
        networks = _allowed_networks()

        if action == "dns_lookup":
            target = str(payload.get("target") or "").strip().lower()
            response = self._do_dns_lookup(target, networks, trace_id, started)
        elif action == "tcp_connect":
            target = str(payload.get("target") or "").strip().lower()
            raw_port = payload.get("port")
            response = self._do_tcp_connect(target, raw_port, networks, timeout, trace_id, started)
        elif action == "routes":
            response = self._do_read_routes(trace_id, started)
        else:
            response = self._do_read_listening_ports(trace_id, started)

        self.last_response = response
        return response.render_text(max_characters=max_chars)

    def _do_dns_lookup(
        self,
        target: str,
        networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network],
        trace_id: str,
        started: float,
    ) -> DataSourceResponse:
        now = datetime.now(timezone.utc).isoformat()
        if not target or not _is_host_allowed(target, networks):
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"dns_lookup:{target}",
                request=None,
                error_type="allowlist_denied",
                message=f"Target '{target}' is not in the network_diag allowlist.",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )
        try:
            infos = socket.getaddrinfo(target, None)
            ips = sorted({info[4][0] for info in infos})
        except socket.gaierror as exc:
            return DataSourceResponse(
                source="local:network_diag",
                query=f"dns_lookup:{target}",
                time_range={"start": now, "end": now},
                data=[],
                summary={"message": f"DNS lookup returned no address for '{target}': {exc}"},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
                duration_ms=self._elapsed_ms(started),
            )
        except OSError as exc:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"dns_lookup:{target}",
                request=None,
                error_type="network_error",
                message=str(exc),
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        disallowed = [ip for ip in ips if not _is_ip_allowed(ip, networks)]
        if disallowed:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"dns_lookup:{target}",
                request=None,
                error_type="dns_rebinding_blocked",
                message=(
                    f"Resolved IP(s) {disallowed} for '{target}' fall outside allowed CIDRs."
                ),
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        duration = self._elapsed_ms(started)
        return DataSourceResponse(
            source="local:network_diag",
            query=f"dns_lookup:{target}",
            time_range={"start": now, "end": now},
            data=[{"action": "dns_lookup", "target": target, "resolved_ips": ips, "latency_ms": duration}],
            summary={"action": "dns_lookup", "target": target, "resolved_ips": ips, "latency_ms": duration},
            trace_id=trace_id,
            status=DataSourceStatus.SUCCESS,
            duration_ms=duration,
        )

    def _do_tcp_connect(
        self,
        target: str,
        raw_port: Any,
        networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network],
        timeout: float,
        trace_id: str,
        started: float,
    ) -> DataSourceResponse:
        now = datetime.now(timezone.utc).isoformat()
        if not target or not _is_host_allowed(target, networks):
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{raw_port}",
                request=None,
                error_type="allowlist_denied",
                message=f"Target '{target}' is not in the network_diag allowlist.",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{raw_port}",
                request=None,
                error_type="validation_error",
                message="A valid integer port from the allowlist is required.",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )
        if port not in ALLOWED_PORTS:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{port}",
                request=None,
                error_type="allowlist_denied",
                message=f"Port {port} is not in the network_diag port allowlist.",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        # Resolve first and verify IP is inside allowed CIDRs (DNS rebinding protection).
        try:
            infos = socket.getaddrinfo(target, port, type=socket.SOCK_STREAM)
            ips = sorted({info[4][0] for info in infos})
        except socket.gaierror as exc:
            return DataSourceResponse(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{port}",
                time_range={"start": now, "end": now},
                data=[],
                summary={"message": f"DNS resolution failed for '{target}': {exc}"},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
                duration_ms=self._elapsed_ms(started),
            )

        disallowed = [ip for ip in ips if not _is_ip_allowed(ip, networks)]
        if disallowed:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{port}",
                request=None,
                error_type="dns_rebinding_blocked",
                message=(
                    f"Resolved IP(s) {disallowed} for '{target}' fall outside allowed CIDRs."
                ),
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        resolved_ip = ips[0]
        try:
            connect_started = time.perf_counter()
            with socket.create_connection((resolved_ip, port), timeout=timeout):
                latency_ms = round((time.perf_counter() - connect_started) * 1000, 2)
        except socket.timeout:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{port}",
                request=None,
                error_type="timeout",
                message=f"TCP connect to {target}:{port} ({resolved_ip}) timed out after {timeout}s.",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )
        except OSError as exc:
            return DataSourceResponse.error(
                source="local:network_diag",
                query=f"tcp_connect:{target}:{port}",
                request=None,
                error_type="unreachable",
                message=f"TCP connect to {target}:{port} ({resolved_ip}) failed: {exc}",
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        return DataSourceResponse(
            source="local:network_diag",
            query=f"tcp_connect:{target}:{port}",
            time_range={"start": now, "end": now},
            data=[
                {
                    "action": "tcp_connect",
                    "target": target,
                    "port": port,
                    "resolved_ip": resolved_ip,
                    "reachable": True,
                    "latency_ms": latency_ms,
                }
            ],
            summary={
                "action": "tcp_connect",
                "target": target,
                "port": port,
                "reachable": True,
                "latency_ms": latency_ms,
            },
            trace_id=trace_id,
            status=DataSourceStatus.SUCCESS,
            duration_ms=self._elapsed_ms(started),
        )

    def _do_read_routes(self, trace_id: str, started: float) -> DataSourceResponse:
        now = datetime.now(timezone.utc).isoformat()
        route_file = self._proc_net_dir / "route"
        if not route_file.is_file():
            return DataSourceResponse(
                source="local:network_diag",
                query="routes",
                time_range={"start": now, "end": now},
                data=[],
                summary={"message": f"{route_file} is not available on this OS/runtime."},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
                duration_ms=self._elapsed_ms(started),
            )
        try:
            lines = route_file.read_text(encoding="utf-8").splitlines()
            routes = []
            for line in lines[1:]:
                parts = line.split()
                if len(parts) < 8:
                    continue
                routes.append(
                    {
                        "iface": parts[0],
                        "destination": _hex_to_ipv4(parts[1]),
                        "gateway": _hex_to_ipv4(parts[2]),
                        "mask": _hex_to_ipv4(parts[7]),
                    }
                )
        except (OSError, ValueError, struct.error) as exc:
            return DataSourceResponse.error(
                source="local:network_diag",
                query="routes",
                request=None,
                error_type="permission_or_parse_error",
                message=str(exc),
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        status = DataSourceStatus.SUCCESS if routes else DataSourceStatus.NO_DATA
        return DataSourceResponse(
            source="local:network_diag",
            query="routes",
            time_range={"start": now, "end": now},
            data=routes,
            summary={"action": "routes", "route_count": len(routes)},
            trace_id=trace_id,
            status=status,
            duration_ms=self._elapsed_ms(started),
        )

    def _do_read_listening_ports(self, trace_id: str, started: float) -> DataSourceResponse:
        now = datetime.now(timezone.utc).isoformat()
        tcp_file = self._proc_net_dir / "tcp"
        if not tcp_file.is_file():
            return DataSourceResponse(
                source="local:network_diag",
                query="listening_ports",
                time_range={"start": now, "end": now},
                data=[],
                summary={"message": f"{tcp_file} is not available on this OS/runtime."},
                trace_id=trace_id,
                status=DataSourceStatus.NO_DATA,
                duration_ms=self._elapsed_ms(started),
            )
        try:
            lines = tcp_file.read_text(encoding="utf-8").splitlines()
            ports = []
            for line in lines[1:]:
                parts = line.split()
                if len(parts) < 4 or parts[3] != "0A":  # 0A == TCP_LISTEN
                    continue
                ip_hex, port_hex = parts[1].split(":")
                ports.append(
                    {
                        "proto": "tcp",
                        "local_addr": _hex_to_ipv4(ip_hex),
                        "port": int(port_hex, 16),
                        "state": "LISTEN",
                    }
                )
        except (OSError, ValueError, struct.error) as exc:
            return DataSourceResponse.error(
                source="local:network_diag",
                query="listening_ports",
                request=None,
                error_type="permission_or_parse_error",
                message=str(exc),
                trace_id=trace_id,
                duration_ms=self._elapsed_ms(started),
            )

        status = DataSourceStatus.SUCCESS if ports else DataSourceStatus.NO_DATA
        return DataSourceResponse(
            source="local:network_diag",
            query="listening_ports",
            time_range={"start": now, "end": now},
            data=ports,
            summary={"action": "listening_ports", "port_count": len(ports)},
            trace_id=trace_id,
            status=status,
            duration_ms=self._elapsed_ms(started),
        )

    def _finish_error(
        self,
        query: str,
        error_type: str,
        message: str,
        trace_id: str,
        started: float,
        max_chars: int,
    ) -> str:
        response = DataSourceResponse.error(
            source="local:network_diag",
            query=query,
            request=None,
            error_type=error_type,
            message=message,
            trace_id=trace_id,
            duration_ms=self._elapsed_ms(started),
        )
        self.last_response = response
        return response.render_text(max_characters=max_chars)

    @staticmethod
    def _reject_forbidden_fields(payload: Dict[str, Any]) -> str:
        forbidden = [
            key
            for key in ("cmd", "command", "shell", "filter", "tcpdump", "bpf", "flags", "args")
            if payload.get(key) not in (None, "")
        ]
        if forbidden:
            return (
                f"Forbidden parameter(s): {', '.join(forbidden)}. "
                "network_diag does not accept shell commands or packet filter expressions."
            )
        return ""

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.perf_counter() - started) * 1000)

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
