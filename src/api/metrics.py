"""Application metrics exposed to Prometheus."""

from prometheus_client import Counter, Gauge, Histogram


HTTP_REQUESTS = Counter(
    "sre_http_requests_total",
    "HTTP requests handled by the API.",
    ("method", "path", "status"),
)

HTTP_REQUEST_DURATION = Histogram(
    "sre_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ("method", "path"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "sre_http_requests_in_progress",
    "HTTP requests currently being processed.",
)

ALERTS_RECEIVED = Counter(
    "sre_alerts_received_total",
    "Alertmanager alerts grouped by processing result.",
    ("result",),
)

INVESTIGATIONS = Counter(
    "sre_investigations_total",
    "Incident investigations grouped by trigger and result.",
    ("trigger", "status"),
)

INVESTIGATION_DURATION = Histogram(
    "sre_investigation_duration_seconds",
    "End-to-end incident investigation duration.",
    ("trigger",),
    buckets=(0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)

INVESTIGATIONS_IN_PROGRESS = Gauge(
    "sre_investigations_in_progress",
    "Incident investigations currently running.",
)

DATASOURCE_REQUESTS = Counter(
    "sre_datasource_requests_total",
    "Live data-source requests grouped by outcome.",
    ("source", "operation", "status", "error_type"),
)

DATASOURCE_DURATION = Histogram(
    "sre_datasource_request_duration_seconds",
    "Live data-source request duration.",
    ("source", "operation"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)

DATASOURCE_TRUNCATED = Counter(
    "sre_datasource_truncated_total",
    "Data-source responses truncated by safety limits.",
    ("source", "operation"),
)

DATASOURCE_MAPPING_ERRORS = Counter(
    "sre_datasource_mapping_errors_total",
    "Data-source or context mapping failures.",
    ("source", "error_type"),
)
