"""Shared request and response contracts for live data sources."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class DataSourceStatus(str, Enum):
    SUCCESS = "success"
    NO_DATA = "no_data"
    ERROR = "error"


class QueryTimeRange(BaseModel):
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def normalize_timezone(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def validate_order(self) -> "QueryTimeRange":
        if self.start > self.end:
            raise ValueError("query start must not be after query end")
        return self

    def to_json(self) -> Dict[str, str]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
        }


class BaseQueryRequest(BaseModel):
    service: str = Field(max_length=128)
    environment: str = Field(max_length=64)
    cluster: Optional[str] = Field(default=None, max_length=128)
    namespace: Optional[str] = Field(default=None, max_length=128)
    start: datetime
    end: datetime
    trace_id: str = Field(max_length=64)
    max_results: int = Field(default=100, ge=1, le=1000)

    @field_validator("service", "environment", "trace_id")
    @classmethod
    def require_non_empty_text(cls, value: str) -> str:
        value = value.strip()
        if not value or value.lower() == "unknown":
            raise ValueError("value must be a resolved, non-unknown string")
        return value

    @field_validator("cluster", "namespace")
    @classmethod
    def normalize_optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("start", "end")
    @classmethod
    def normalize_timezone(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def validate_time_range(self) -> "BaseQueryRequest":
        if self.start > self.end:
            raise ValueError("query start must not be after query end")
        return self

    def time_range(self) -> QueryTimeRange:
        return QueryTimeRange(start=self.start, end=self.end)


class MetricQueryRequest(BaseQueryRequest):
    metric: str = Field(max_length=200)
    step_seconds: int = Field(default=30, ge=1, le=3600)
    max_points: int = Field(default=240, ge=2, le=2000)
    max_series: int = Field(default=20, ge=1, le=200)
    query: Optional[str] = Field(default=None, max_length=10000)

    @field_validator("metric")
    @classmethod
    def require_metric(cls, value: str) -> str:
        value = value.strip()
        if not value or value.lower() == "unknown":
            raise ValueError("metric must be resolved")
        return value


class LogQueryRequest(BaseQueryRequest):
    text: str = Field(default="", max_length=4000)
    level: Optional[str] = Field(default=None, max_length=32)
    max_characters: int = Field(default=12000, ge=200, le=100000)

    @field_validator("level")
    @classmethod
    def normalize_level(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip().upper()
        return value or None


class DataSourceResponse(BaseModel):
    source: str
    query: str
    time_range: Dict[str, str]
    data: List[Dict[str, Any]] = Field(default_factory=list)
    summary: Dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False
    error_type: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    trace_id: str
    status: DataSourceStatus = DataSourceStatus.SUCCESS
    duration_ms: int = 0

    @classmethod
    def error(
        cls,
        *,
        source: str,
        query: str,
        request: Optional[BaseQueryRequest],
        error_type: str,
        message: str,
        trace_id: str = "",
        duration_ms: int = 0,
    ) -> "DataSourceResponse":
        time_range = (
            request.time_range().to_json()
            if request is not None
            else {"start": "", "end": ""}
        )
        return cls(
            source=source,
            query=query,
            time_range=time_range,
            data=[],
            summary={"message": message},
            truncated=False,
            error_type=error_type,
            warnings=[],
            trace_id=trace_id or getattr(request, "trace_id", ""),
            status=DataSourceStatus.ERROR,
            duration_ms=duration_ms,
        )

    @property
    def succeeded(self) -> bool:
        return self.status == DataSourceStatus.SUCCESS

    def render_text(
        self,
        max_items: int = 20,
        max_characters: int = 12000,
    ) -> str:
        header = (
            f"[{self.status.value}] {self.source} query={self.query} "
            f"start={self.time_range.get('start', '')} "
            f"end={self.time_range.get('end', '')} "
            f"trace_id={self.trace_id}"
        )
        summary = self.summary or {}
        lines = [header, f"Summary: {summary}"]
        if self.error_type:
            lines.append(f"Error type: {self.error_type}")
        for warning in self.warnings:
            lines.append(f"Warning: {warning}")
        if self.truncated:
            lines.append("Result was truncated by configured safety limits.")

        rendered_length = len("\n".join(lines))
        for item in self.data[:max_items]:
            item_text = str(item)
            remaining = max_characters - rendered_length
            if remaining <= 0:
                self.truncated = True
                lines.append("... result text truncated by character limit")
                break
            if len(item_text) > remaining:
                item_text = item_text[:remaining]
                self.truncated = True
            lines.append(item_text)
            rendered_length += len(item_text) + 1
        if len(self.data) > max_items:
            lines.append(f"... {len(self.data) - max_items} additional records omitted")
            self.truncated = True
        return "\n".join(lines)
