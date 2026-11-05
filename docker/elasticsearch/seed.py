"""Seed local Elasticsearch with logs relative to the current time."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


BASE_URL = os.getenv("ELASTICSEARCH_URL", "http://localhost:9200").rstrip("/")
TEMPLATE_PATH = Path(__file__).with_name("index-template.json")


def request(method: str, path: str, body: bytes, content_type: str) -> bytes:
    req = Request(
        BASE_URL + path,
        data=body,
        method=method,
        headers={"Content-Type": content_type},
    )
    with urlopen(req, timeout=10) as response:
        return response.read()


def wait_for_elasticsearch() -> None:
    for _ in range(60):
        try:
            with urlopen(BASE_URL, timeout=5):
                return
        except (URLError, TimeoutError):
            time.sleep(2)
    raise RuntimeError("Elasticsearch did not become ready")


def document(
    timestamp: datetime,
    service: str,
    namespace: str,
    pod: str,
    level: str,
    message: str,
    trace_id: str,
) -> dict:
    return {
        "@timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "service": {"name": service},
        "environment": "development",
        "cluster": "local",
        "kubernetes": {
            "namespace": namespace,
            "pod": {"name": pod},
            "container": {"name": service},
        },
        "log": {"level": level},
        "message": message,
        "trace": {"id": trace_id},
        "host": {"name": pod},
    }


def main() -> None:
    wait_for_elasticsearch()
    template = TEMPLATE_PATH.read_bytes()
    request(
        "PUT",
        "/_index_template/sre-logs",
        template,
        "application/json",
    )

    now = datetime.now(timezone.utc)
    records = [
        (
            "checkout-1",
            document(
                now - timedelta(minutes=5),
                "checkout-service",
                "checkout",
                "checkout-7d9f",
                "WARN",
                "DB connection pool: 8/10 connections in use",
                "seed-checkout-001",
            ),
        ),
        (
            "checkout-2",
            document(
                now - timedelta(minutes=2),
                "checkout-service",
                "checkout",
                "checkout-7d9f",
                "ERROR",
                "DB connection pool exhausted while waiting for a connection",
                "seed-checkout-002",
            ),
        ),
        (
            "checkout-3",
            document(
                now - timedelta(minutes=1),
                "checkout-service",
                "checkout",
                "checkout-7d9f",
                "ERROR",
                "Query timeout: full table scan; token=secret-demo-value",
                "seed-checkout-003",
            ),
        ),
        (
            "auth-1",
            document(
                now - timedelta(minutes=2),
                "auth-service",
                "auth",
                "auth-6b8f",
                "ERROR",
                "JVM memory pressure rising; full GC is running repeatedly",
                "seed-auth-001",
            ),
        ),
        (
            "payment-1",
            document(
                now - timedelta(minutes=2),
                "payment-service",
                "payment",
                "payment-85cf",
                "ERROR",
                "Stripe API returned 429 Too Many Requests; payment failed",
                "seed-payment-001",
            ),
        ),
    ]

    lines = []
    for doc_id, source in records:
        lines.append(
            json.dumps(
                {"index": {"_index": "sre-logs-000001", "_id": doc_id}}
            )
        )
        lines.append(json.dumps(source))
    body = ("\n".join(lines) + "\n").encode("utf-8")
    result = json.loads(
        request(
            "POST",
            "/_bulk?refresh=true",
            body,
            "application/x-ndjson",
        )
    )
    if result.get("errors"):
        raise RuntimeError(f"Elasticsearch bulk seed failed: {result}")


if __name__ == "__main__":
    main()
