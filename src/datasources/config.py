"""Versioned data-source and field-mapping configuration."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "data_sources.yaml"
ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


class DataSourceConfigError(RuntimeError):
    pass


class HttpDataSourceConfig(BaseModel):
    url: str
    timeout_seconds: float = Field(default=8.0, gt=0, le=120)
    connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    max_retries: int = Field(default=1, ge=0, le=5)
    verify_tls: bool = True
    ca_cert_path: Optional[str] = None
    client_cert_path: Optional[str] = None
    client_key_path: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    token: Optional[str] = None
    api_key: Optional[str] = None
    tenant_id: Optional[str] = None
    headers: Dict[str, str] = Field(default_factory=dict)
    circuit_failure_threshold: int = Field(default=3, ge=1, le=20)
    circuit_recovery_seconds: float = Field(default=30.0, gt=0, le=600)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("data-source URL must start with http:// or https://")
        return value


class ServiceMapping(BaseModel):
    environment: str
    cluster: Optional[str] = None
    namespace: Optional[str] = None
    prometheus: str = "default"
    elasticsearch: str = "default"


class MetricMapping(BaseModel):
    query: str
    lookback_seconds: int = Field(default=1800, ge=60, le=86400)
    post_alert_seconds: int = Field(default=300, ge=0, le=3600)
    step_seconds: int = Field(default=30, ge=1, le=3600)


class HostMetricMapping(BaseModel):
    query: str
    lookback_seconds: int = Field(default=1800, ge=60, le=86400)
    post_alert_seconds: int = Field(default=300, ge=0, le=3600)
    step_seconds: int = Field(default=30, ge=1, le=3600)


class AlertMapping(BaseModel):
    metric: Optional[str] = None
    metric_query: Optional[str] = None
    metric_lookback_seconds: int = Field(default=1800, ge=60, le=86400)
    metric_post_alert_seconds: int = Field(default=300, ge=0, le=3600)
    metric_step_seconds: int = Field(default=30, ge=1, le=3600)
    log_text: str = ""
    log_level: Optional[str] = None
    log_lookback_seconds: int = Field(default=600, ge=60, le=86400)
    log_post_alert_seconds: int = Field(default=120, ge=0, le=3600)


class ElasticsearchFields(BaseModel):
    timestamp: str = "@timestamp"
    service: str = "service.name"
    environment: str = "environment"
    cluster: str = "cluster"
    namespace: str = "kubernetes.namespace"
    pod: str = "kubernetes.pod.name"
    container: str = "kubernetes.container.name"
    level: str = "log.level"
    message: str = "message"
    trace_id: str = "trace.id"
    host: str = "host.name"
    exception: str = "error.stack_trace"


class ElasticsearchMapping(BaseModel):
    index: str = "sre-logs-*"
    fields: ElasticsearchFields = Field(default_factory=ElasticsearchFields)


class DataSourceSettings(BaseModel):
    version: int = Field(default=1, ge=1)
    mode: str = "sample"
    datasources: Dict[str, Dict[str, HttpDataSourceConfig]]
    services: Dict[str, ServiceMapping]
    metrics: Dict[str, MetricMapping] = Field(default_factory=dict)
    host_metrics: Dict[str, HostMetricMapping] = Field(default_factory=dict)
    alerts: Dict[str, AlertMapping] = Field(default_factory=dict)
    elasticsearch: ElasticsearchMapping = Field(default_factory=ElasticsearchMapping)
    required_labels: List[str] = Field(
        default_factory=lambda: ["service", "environment", "metric"]
    )

    def prometheus(self, name: str) -> HttpDataSourceConfig:
        return self._datasource("prometheus", name)

    def elasticsearch_client(self, name: str) -> HttpDataSourceConfig:
        return self._datasource("elasticsearch", name)

    def _datasource(self, kind: str, name: str) -> HttpDataSourceConfig:
        entries = self.datasources.get(kind, {})
        if name not in entries:
            raise DataSourceConfigError(
                f"Unknown {kind} data source '{name}'. "
                f"Available: {sorted(entries)}"
            )
        return entries[name]


def _expand_env(value):
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            return os.getenv(name, default or "")

        return ENV_PATTERN.sub(replace, value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


def _apply_env_overrides(data: dict) -> dict:
    mode = os.getenv("DATA_SOURCE_MODE")
    if mode:
        data["mode"] = mode

    prometheus = data.setdefault("datasources", {}).setdefault("prometheus", {})
    prometheus_default = prometheus.setdefault("default", {})
    prometheus_overrides = {
        "url": "PROMETHEUS_URL",
        "username": "PROMETHEUS_USERNAME",
        "password": "PROMETHEUS_PASSWORD",
        "token": "PROMETHEUS_TOKEN",
        "tenant_id": "PROMETHEUS_TENANT_ID",
        "timeout_seconds": "PROMETHEUS_TIMEOUT_SECONDS",
        "connect_timeout_seconds": "PROMETHEUS_CONNECT_TIMEOUT_SECONDS",
        "max_retries": "PROMETHEUS_MAX_RETRIES",
        "ca_cert_path": "PROMETHEUS_CA_CERT_PATH",
        "client_cert_path": "PROMETHEUS_CLIENT_CERT_PATH",
        "client_key_path": "PROMETHEUS_CLIENT_KEY_PATH",
    }
    for field, env_name in prometheus_overrides.items():
        if os.getenv(env_name) is not None:
            prometheus_default[field] = os.getenv(env_name)

    elasticsearch = data.setdefault("datasources", {}).setdefault(
        "elasticsearch", {}
    )
    elasticsearch_default = elasticsearch.setdefault("default", {})
    elasticsearch_overrides = {
        "url": "ELK_URL",
        "username": "ELK_USERNAME",
        "password": "ELK_PASSWORD",
        "token": "ELK_TOKEN",
        "api_key": "ELK_API_KEY",
        "tenant_id": "ELK_TENANT_ID",
        "timeout_seconds": "ELK_TIMEOUT_SECONDS",
        "connect_timeout_seconds": "ELK_CONNECT_TIMEOUT_SECONDS",
        "max_retries": "ELK_MAX_RETRIES",
        "ca_cert_path": "ELK_CA_CERT_PATH",
        "client_cert_path": "ELK_CLIENT_CERT_PATH",
        "client_key_path": "ELK_CLIENT_KEY_PATH",
    }
    for field, env_name in elasticsearch_overrides.items():
        if os.getenv(env_name) is not None:
            elasticsearch_default[field] = os.getenv(env_name)

    index = os.getenv("ELK_INDEX")
    if index:
        data.setdefault("elasticsearch", {})["index"] = index
    return data


def load_data_source_settings(
    path: Optional[str | Path] = None,
) -> DataSourceSettings:
    config_path = Path(
        path or os.getenv("DATA_SOURCE_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    if not config_path.is_file():
        raise DataSourceConfigError(
            f"Data-source config not found: {config_path}"
        )
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        expanded = _expand_env(raw)
        expanded = _apply_env_overrides(expanded)
        settings = DataSourceSettings.model_validate(expanded)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise DataSourceConfigError(
            f"Invalid data-source config {config_path}: {exc}"
        ) from exc

    settings.mode = settings.mode.strip().lower()
    if settings.mode not in {"sample", "live"}:
        raise DataSourceConfigError(
            "DATA_SOURCE_MODE must be either 'sample' or 'live'"
        )
    return settings


def validate_runtime_settings(
    app_env: str,
    settings: DataSourceSettings,
) -> None:
    if app_env.strip().lower() == "production" and settings.mode != "live":
        raise DataSourceConfigError(
            "DATA_SOURCE_MODE must be 'live' when APP_ENV=production"
        )


def render_template(template: str, values: Dict[str, str]) -> str:
    """Render only explicit {{name}} placeholders, preserving PromQL braces."""
    def replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        value = values.get(key)
        if value is None or str(value).strip() == "":
            raise ValueError(
                f"query template requires missing value '{key}'"
            )
        escaped = (
            str(value)
            .replace("\\", "\\\\")
            .replace("\n", "\\n")
            .replace('"', '\\"')
        )
        return escaped

    return re.sub(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", replace, template)
