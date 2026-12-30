"""Prometheus demo exporter with manual, on-demand fault injection.

By default every service stays healthy at its baseline values. A fault is
injected only when an operator calls the control endpoint, which makes the
Prometheus -> Alertmanager -> webhook -> investigation pipeline fully real
while the trigger stays under human control (no rotating automatic faults).

Control API:
  GET  /healthz
  GET  /metrics
  GET  /control            -> current fault state
  POST /control/inject     -> {"service": "checkout-service", "profile": "checkout", "duration_seconds": 600}
  POST /control/reset      -> clear all injected faults

Available profiles: checkout, auth, payment (defaults to a service's own profile).
"""

import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


RAMP_SECONDS = 10.0
# Long enough to stay active while the full AI investigation runs (~6 min),
# so the report can observe both fault ramp-up and recovery evidence.
DEFAULT_DURATION_SECONDS = 600

_lock = threading.Lock()
_faults: dict[str, dict] = {}


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def pulse(position: float, start: float, ramp: float, hold: float) -> float:
    """Return a 0..1 pulse with linear ramp-up, hold, and linear fall."""
    if position < start:
        return 0.0

    elapsed = position - start
    if elapsed < ramp:
        return elapsed / ramp

    if elapsed < ramp + hold:
        return 1.0

    fall_elapsed = elapsed - ramp - hold
    if fall_elapsed < ramp:
        return 1.0 - (fall_elapsed / ramp)

    return 0.0


SERVICES = {
    "checkout-service": {
        "profile": "checkout",
        "metrics": {
            "http_request_duration_p99": ("up", 0.3, 8.3),
            "db_pool_active_connections": ("up", 3.0, 10.0),
            "db_query_duration_p99_ms": ("up", 45.0, 30000.0),
            "request_queue_depth": ("up", 12.0, 450.0),
        },
    },
    "auth-service": {
        "profile": "auth",
        "metrics": {
            "pod_memory_usage_percent": ("up", 22.0, 97.0),
            "session_cache_entries": ("up", 500.0, 52000.0),
            "gc_pause_ms": ("up", 5.0, 2100.0),
            "auth_requests_per_sec": ("wave", 320.0, 520.0),
        },
    },
    "payment-service": {
        "profile": "payment",
        "metrics": {
            "payment_success_rate": ("down", 99.5, 23.0),
            "stripe_api_calls_per_min": ("up", 45.0, 1400.0),
            "stripe_api_error_rate": ("up", 0.5, 95.0),
            "failed_payments_count": ("up", 0.0, 520.0),
        },
    },
}

PROFILES = {
    name: (lambda t: pulse(t, 0, RAMP_SECONDS, 1e9))
    for name in ("checkout", "auth", "payment")
}

INTEGER_METRICS = {
    "db_pool_active_connections",
    "request_queue_depth",
    "session_cache_entries",
    "stripe_api_calls_per_min",
    "failed_payments_count",
}


def metric_value(mode: str, baseline: float, peak: float, progress: float, noise: float) -> float:
    if mode == "down":
        # baseline is the healthy value; peak is the faulty value
        value = baseline + (peak - baseline) * progress
    elif mode == "wave":
        value = baseline + (peak - baseline) * progress * (1.0 - 0.5 * progress)
    else:
        value = baseline + (peak - baseline) * progress

    return value + random.uniform(-noise, noise)


def active_progress(service: str, now: float) -> float:
    """Return 0..1 fault progress for a service, based on manual injections."""
    with _lock:
        fault = _faults.get(service)
    if not fault:
        return 0.0
    if now >= fault["expires_at"]:
        with _lock:
            _faults.pop(service, None)
        return 0.0
    elapsed = now - fault["started_at"]
    return PROFILES[fault["profile"]](elapsed)


def render_metrics() -> bytes:
    now = time.time()
    lines: list[str] = []
    for service, config in SERVICES.items():
        progress = active_progress(service, now)
        for metric_name, (mode, baseline, peak) in config["metrics"].items():
            noise = max((peak - baseline) * 0.01, 0.2)
            value = metric_value(mode, baseline, peak, progress, noise)
            rendered = f"{value:.0f}" if metric_name in INTEGER_METRICS else f"{value:.2f}"
            lines.append(f"# HELP {metric_name} simulated metric for {service}")
            lines.append(f"# TYPE {metric_name} gauge")
            lines.append(f'{metric_name}{{service="{service}"}} {rendered}')
    return ("\n".join(lines) + "\n").encode("utf-8")


def fault_state() -> dict:
    now = time.time()
    with _lock:
        snapshot = dict(_faults)
    state = {}
    for service, config in SERVICES.items():
        fault = snapshot.get(service)
        if fault and now < fault["expires_at"]:
            state[service] = {
                "active": True,
                "profile": fault["profile"],
                "progress": round(PROFILES[fault["profile"]](now - fault["started_at"]), 2),
                "remaining_seconds": int(fault["expires_at"] - now),
            }
        else:
            state[service] = {"active": False}
    return state


class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._json(200, {"status": "ok", "mode": "manual"})
            return
        if path == "/metrics":
            body = render_metrics()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/control":
            self._json(200, {"faults": fault_state()})
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        from urllib.parse import parse_qs
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._json(400, {"error": "invalid json"})
            return

        if path == "/control/inject":
            service = payload.get("service", "")
            if service not in SERVICES:
                self._json(400, {"error": "unknown service", "valid": list(SERVICES)})
                return
            profile = payload.get("profile", SERVICES[service]["profile"])
            if profile not in PROFILES:
                self._json(400, {"error": "unknown profile", "valid": list(PROFILES)})
                return
            try:
                duration = float(payload.get("duration_seconds", DEFAULT_DURATION_SECONDS))
            except (TypeError, ValueError):
                self._json(400, {"error": "duration_seconds must be a number"})
                return
            duration = max(30.0, min(duration, 1800.0))
            now = time.time()
            with _lock:
                _faults[service] = {
                    "profile": profile,
                    "started_at": now,
                    "expires_at": now + duration,
                }
            self._json(200, {
                "ok": True,
                "service": service,
                "profile": profile,
                "duration_seconds": int(duration),
                "message": "fault injected; Prometheus will detect it after for:30s",
            })
            return

        if path == "/control/reset":
            with _lock:
                _faults.clear()
            self._json(200, {"ok": True, "message": "all faults cleared"})
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, message_format: str, *args: object) -> None:
        print(f"[demo-exporter] {message_format % args}", flush=True)


if __name__ == "__main__":
    port = int(os.getenv("DEMO_EXPORTER_PORT", "8001"))
    print(f"demo-exporter listening on :{port} (manual fault injection mode)", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
