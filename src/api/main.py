"""
FastAPI server for the SRE On-Call Agent.

Run with: uvicorn src.api.main:app --reload --port 8000

Endpoints:
  GET  /                                — monitoring dashboard (static frontend)
  GET  /health                          — liveness check
  GET  /ready                           — MySQL readiness check
  GET  /metrics                         — Prometheus metrics
  GET  /incidents/fixtures              — list available sample incident IDs
  POST /incidents/investigate           — run the full 3-agent pipeline (sync)
  GET  /incidents/investigate/stream    — run pipeline with SSE streaming (for frontend)
  POST /webhook/alert                   — receive Alertmanager webhook alerts
  GET  /webhook/events                  — stream alert and investigation events (SSE)
  GET  /incidents/{id}/report           — retrieve a report generated this session
  GET  /incidents/reports               — list historical reports (MySQL)
  GET  /incidents/reports/{rid}         — retrieve a historical report by run id
  GET  /incidents/reports/{rid}/download — download a report as Markdown
  POST /incidents/reports/batch-delete   — delete selected owned reports
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from src.agents.pipeline import run_pipeline, list_incidents, load_incident
from src.api.auth import (
    cleanup_expired_tokens,
    get_current_user,
    router as auth_router,
)
from src.api import db
from src.api import metrics
from src.core.llm_client import HelloAgentsLLM
from src.datasources.config import (
    DataSourceConfigError,
    load_data_source_settings,
    validate_runtime_settings,
)
from src.datasources.context import (
    IncidentContextError,
    apply_context_to_incident,
    parse_timestamp,
    resolve_incident_context,
)

# 兜底：无论控制台/重定向使用何种编码（如 Windows GBK），
# 强制 stdout/stderr 按 UTF-8 输出，避免 emoji/中文打印触发 UnicodeEncodeError。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize dependencies and keep the loop for worker-thread SSE events."""
    global _main_loop
    await asyncio.to_thread(db.init_db_with_retry)
    try:
        data_source_settings = load_data_source_settings()
    except DataSourceConfigError as exc:
        raise RuntimeError(str(exc)) from exc
    validate_runtime_settings(APP_ENV, data_source_settings)
    removed_tokens = await asyncio.to_thread(cleanup_expired_tokens)
    if removed_tokens:
        logger.info("Removed %s expired authentication tokens", removed_tokens)
    if not WEBHOOK_TOKEN or (
        APP_ENV == "production" and WEBHOOK_TOKEN == DEFAULT_WEBHOOK_TOKEN
    ):
        raise RuntimeError("WEBHOOK_TOKEN must be set to a non-default value")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", WEBHOOK_TOKEN):
        raise RuntimeError(
            "WEBHOOK_TOKEN may contain only letters, numbers, dot, underscore, "
            "tilde, and hyphen"
        )
    if WEBHOOK_TOKEN == DEFAULT_WEBHOOK_TOKEN:
        logger.warning("Using the development WEBHOOK_TOKEN; do not use it in production")
    _main_loop = asyncio.get_running_loop()
    try:
        yield
    finally:
        _main_loop = None
        await asyncio.to_thread(db.close_pool)


app = FastAPI(
    title="SRE On-Call Agent",
    description="AI-powered incident triage and post-mortem generation",
    version="1.3.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_cache_static(request, call_next):
    """静态资源与页面响应禁用缓存，确保前端更新后浏览器立即拿到最新版本
    （避免用户看到旧页面，误以为功能没上线）。"""
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/login.html") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.middleware("http")
async def prometheus_http_metrics(request: Request, call_next):
    """Record HTTP traffic using the resolved route instead of raw URL values."""
    if request.url.path == "/metrics":
        return await call_next(request)

    metrics.HTTP_REQUESTS_IN_PROGRESS.inc()
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        path = getattr(route, "path", None) or "unmatched"
        elapsed = time.perf_counter() - started
        metrics.HTTP_REQUESTS.labels(
            request.method,
            path,
            str(status_code),
        ).inc()
        metrics.HTTP_REQUEST_DURATION.labels(request.method, path).observe(elapsed)
        metrics.HTTP_REQUESTS_IN_PROGRESS.dec()


app.include_router(auth_router)

# In-memory store for this process's reports (owner, incident_id) -> result
_report_store: Dict[Tuple[str, str], Any] = {}


# ---------------------------------------------------------------------------
# MySQL persistence
# ---------------------------------------------------------------------------
def _save_report(result: Dict[str, Any], owner_username: str) -> None:
    db.execute(
        "INSERT INTO reports "
        "(incident_id, service, severity, owner_username, created_at, payload) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (
            result["incident_id"],
            result.get("service", ""),
            result.get("severity", ""),
            owner_username,
            time.strftime("%Y-%m-%d %H:%M:%S"),
            json.dumps(result, ensure_ascii=False),
        ),
    )


def _persist_report(
    result: Dict[str, Any],
    owner_username: str,
    emit: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> bool:
    """Persist a completed investigation without discarding it on DB failure."""
    try:
        _save_report(result, owner_username)
        return True
    except Exception as exc:
        logger.exception("Failed to persist report %s", result.get("incident_id"))
        if emit:
            emit(
                {
                    "type": "persistence_warning",
                    "message": f"Report persistence failed: {exc}",
                }
            )
        return False


class InvestigateRequest(BaseModel):
    incident_id: str


class BatchDeleteReportsRequest(BaseModel):
    ids: List[int] = Field(min_length=1, max_length=100)

    @field_validator("ids")
    @classmethod
    def validate_ids(cls, ids: List[int]) -> List[int]:
        unique_ids = list(dict.fromkeys(ids))
        if any(report_id <= 0 for report_id in unique_ids):
            raise ValueError("report ids must be positive integers")
        return unique_ids


# ---------------------------------------------------------------------------
# Basic endpoints
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    """Serve the monitoring dashboard."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/login.html")
def login_page():
    """Serve the login / register / password-recovery page."""
    return FileResponse(STATIC_DIR / "login.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness check used by container and Kubernetes probes."""
    if not db.is_ready():
        raise HTTPException(status_code=503, detail="Database is not ready")
    return {"status": "ready"}


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics():
    """Expose application metrics for Prometheus scraping."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/llm/check")
def check_llm(user: str = Depends(get_current_user)):
    """Verify the configured AI model is reachable with a minimal prompt."""
    try:
        llm = HelloAgentsLLM(verbose=False)
    except ValueError as e:
        return {
            "ok": False,
            "configured": False,
            "model": None,
            "base_url": None,
            "latency_ms": None,
            "reply": "",
            "error": f"LLM 配置不完整: {e}",
            "category": "config_error",
            "message": "LLM 配置缺失",
            "hint": "在 .env 中配置 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_ID（可参考 .env.example）",
        }

    result = llm.check()
    result["configured"] = True
    result["model"] = llm.model
    result["base_url"] = llm.base_url
    return result


@app.get("/incidents/fixtures")
def get_fixtures(user: str = Depends(get_current_user)):
    """List all available sample incident IDs."""
    return {"incidents": list_incidents()}


# ---------------------------------------------------------------------------
# Sync pipeline (kept for CLI/curl compatibility)
# ---------------------------------------------------------------------------
@app.post("/incidents/investigate")
def investigate(req: InvestigateRequest, user: str = Depends(get_current_user)):
    """
    Run the full triage → investigation → post-mortem pipeline synchronously.
    """
    try:
        load_incident(req.incident_id)  # Validate early
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))

    start = time.time()
    metrics.INVESTIGATIONS_IN_PROGRESS.inc()
    try:
        result = run_pipeline(req.incident_id, verbose=False)
    except Exception as e:
        metrics.INVESTIGATIONS.labels("manual", "error").inc()
        metrics.INVESTIGATION_DURATION.labels("manual").observe(time.time() - start)
        raise HTTPException(status_code=500, detail=f"Pipeline error: {e}")
    finally:
        metrics.INVESTIGATIONS_IN_PROGRESS.dec()

    result["elapsed_seconds"] = round(time.time() - start, 1)
    _report_store[(user, req.incident_id)] = result
    _persist_report(result, user)
    metrics.INVESTIGATIONS.labels("manual", "success").inc()
    metrics.INVESTIGATION_DURATION.labels("manual").observe(time.time() - start)
    return result


# ---------------------------------------------------------------------------
# SSE streaming pipeline (for the frontend)
# ---------------------------------------------------------------------------
def _sse(event: Dict[str, Any]) -> str:
    """Format one dict as a Server-Sent-Events message."""
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# Alertmanager webhook ingestion
# ---------------------------------------------------------------------------
DEFAULT_WEBHOOK_TOKEN = "sre-webhook-dev"
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", DEFAULT_WEBHOOK_TOKEN)
WEBHOOK_DEDUP_SECONDS = int(os.getenv("WEBHOOK_DEDUP_SECONDS", "600"))

_alert_subscribers: Set[asyncio.Queue] = set()
_alert_running: Set[str] = set()
_alert_seen: Dict[str, float] = {}
_main_loop: Optional[asyncio.AbstractEventLoop] = None


class AlertmanagerAlert(BaseModel):
    status: str = ""
    labels: Dict[str, str] = Field(default_factory=dict)
    annotations: Dict[str, str] = Field(default_factory=dict)
    startsAt: str = ""
    endsAt: str = ""
    generatorURL: str = ""
    fingerprint: str = ""


class AlertmanagerPayload(BaseModel):
    version: str = ""
    groupKey: str = ""
    truncatedAlerts: int = 0
    status: str = ""
    receiver: str = ""
    groupLabels: Dict[str, str] = Field(default_factory=dict)
    commonLabels: Dict[str, str] = Field(default_factory=dict)
    commonAnnotations: Dict[str, str] = Field(default_factory=dict)
    externalURL: str = ""
    alerts: List[AlertmanagerAlert] = Field(default_factory=list)


def _broadcast(event: Dict[str, Any]) -> None:
    """Deliver one event to every connected SSE subscriber."""
    for queue in tuple(_alert_subscribers):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # A slow browser must not block investigations or other clients.
            pass


def _broadcast_from_thread(event: Dict[str, Any]) -> None:
    """Schedule an event broadcast on the API event loop."""
    if _main_loop is not None and not _main_loop.is_closed():
        _main_loop.call_soon_threadsafe(_broadcast, event)


def _fingerprint_alert(alert: AlertmanagerAlert, labels: Dict[str, str]) -> str:
    if alert.fingerprint:
        return alert.fingerprint
    raw = json.dumps(
        {"labels": labels, "startsAt": alert.startsAt},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _alert_to_incident(
    alert: AlertmanagerAlert,
    common_labels: Dict[str, str],
    common_annotations: Dict[str, str],
) -> Dict[str, Any]:
    """Convert one Alertmanager alert into the pipeline's incident schema."""
    labels = {**common_labels, **alert.labels}
    annotations = {**common_annotations, **alert.annotations}
    fingerprint = _fingerprint_alert(alert, labels)
    alert_name = labels.get("alertname", "unknown_alert")
    service = labels.get("service") or None
    severity = labels.get("severity", "P2")
    environment = (
        labels.get("environment")
        or labels.get("env")
        or None
    )
    cluster = labels.get("cluster") or labels.get("cluster_name")
    namespace = labels.get("namespace") or labels.get("kubernetes_namespace")
    metric = labels.get("metric")

    return {
        "incident_id": f"alert-{fingerprint[:12]}",
        "service": service,
        "severity": severity,
        "environment": environment,
        "cluster": cluster,
        "namespace": namespace,
        "alertname": alert_name,
        "trace_id": f"trace-{uuid.uuid4().hex[:16]}",
        "alert": {
            "metric": metric,
            "value": annotations.get("value", labels.get("value", "N/A")),
            "threshold": annotations.get("threshold", labels.get("threshold", "N/A")),
            "unit": annotations.get("unit", labels.get("unit", "")),
            "timestamp": alert.startsAt,
            "description": annotations.get("description")
            or annotations.get("summary")
            or alert_name,
        },
        "logs": [],
        "metrics": {},
        "labels": labels,
        "annotations": annotations,
        "source": "alertmanager",
        "affected_users": 0,
        "alertmanager": {
            "fingerprint": fingerprint,
            "status": alert.status,
            "generator_url": alert.generatorURL,
            "starts_at": alert.startsAt,
            "ends_at": alert.endsAt,
        },
    }


def _save_alert_event(
    raw_payload: Dict[str, Any],
    incident: Dict[str, Any],
    dedup_key: str,
    processing_status: str = "accepted",
    error_message: Optional[str] = None,
) -> None:
    starts_at = incident.get("alert", {}).get("timestamp") or None
    if starts_at:
        parsed = parse_timestamp(starts_at)
        starts_at = (
            parsed.strftime("%Y-%m-%d %H:%M:%S")
            if parsed is not None
            else None
        )

    db.execute(
        "INSERT INTO alert_events "
        "(trace_id, fingerprint, dedup_key, incident_id, service, environment, "
        "cluster, starts_at, received_at, payload, normalized, "
        "processing_status, error_message) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            incident["trace_id"],
            incident["alertmanager"]["fingerprint"],
            dedup_key,
            incident["incident_id"],
            incident["service"],
            incident["environment"],
            incident.get("cluster"),
            starts_at,
            time.strftime("%Y-%m-%d %H:%M:%S"),
            json.dumps(raw_payload, ensure_ascii=False),
            json.dumps(incident, ensure_ascii=False),
            processing_status,
            error_message,
        ),
    )


def _update_alert_event_status(
    trace_id: str,
    processing_status: str,
    error_message: Optional[str] = None,
) -> None:
    db.execute(
        "UPDATE alert_events SET processing_status = %s, error_message = %s "
        "WHERE trace_id = %s",
        (processing_status, error_message, trace_id),
    )


def _run_alert_investigation(incident: Dict[str, Any], fingerprint: str) -> None:
    """Run a full AI investigation in a worker thread."""
    incident_id = incident["incident_id"]
    started = time.time()
    metrics.INVESTIGATIONS_IN_PROGRESS.inc()

    def emit(event: Dict[str, Any]) -> None:
        payload = dict(event)
        payload["incident_id"] = incident_id
        _broadcast_from_thread(payload)

    try:
        result = run_pipeline(
            incident_id,
            verbose=False,
            emit=emit,
            incident=incident,
        )
        _report_store[("system", incident_id)] = result
        _persist_report(result, "system", emit)
        try:
            _update_alert_event_status(incident["trace_id"], "completed")
        except Exception:
            logger.exception(
                "Failed to mark alert event completed for %s",
                incident["trace_id"],
            )

        emit(
            {
                "type": "alert_done",
                "trace_id": incident["trace_id"],
                "service": incident["service"],
                "severity": incident["severity"],
                "root_cause": result.get("findings", {}).get("root_cause", ""),
            }
        )
        metrics.INVESTIGATIONS.labels("alertmanager", "success").inc()
    except Exception as exc:
        metrics.INVESTIGATIONS.labels("alertmanager", "error").inc()
        try:
            _update_alert_event_status(
                incident["trace_id"],
                "failed",
                str(exc)[:2000],
            )
        except Exception:
            logger.exception(
                "Failed to update alert event status for %s",
                incident["trace_id"],
            )
        emit(
            {
                "type": "alert_error",
                "trace_id": incident["trace_id"],
                "service": incident.get("service", "unknown"),
                "severity": incident.get("severity", "unknown"),
                "message": str(exc),
            }
        )
    finally:
        metrics.INVESTIGATIONS_IN_PROGRESS.dec()
        metrics.INVESTIGATION_DURATION.labels("alertmanager").observe(
            time.time() - started
        )
        _alert_running.discard(fingerprint)


def _prune_seen_alerts(now: float) -> None:
    expired = [
        key
        for key, seen_at in _alert_seen.items()
        if now - seen_at > WEBHOOK_DEDUP_SECONDS
    ]
    for key in expired:
        _alert_seen.pop(key, None)


@app.post("/webhook/alert", status_code=202)
async def alert_webhook(payload: AlertmanagerPayload, request: Request):
    """Receive an Alertmanager webhook and start investigations in background."""
    token = request.headers.get("X-Webhook-Token", "") or request.query_params.get(
        "token", ""
    )
    if not WEBHOOK_TOKEN or not hmac.compare_digest(token, WEBHOOK_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid webhook token")

    now = time.time()
    _prune_seen_alerts(now)
    started: List[Dict[str, str]] = []
    skipped: List[Dict[str, str]] = []
    raw_payload = payload.model_dump(mode="json")

    for alert in payload.alerts:
        if alert.status and alert.status != "firing":
            metrics.ALERTS_RECEIVED.labels("ignored").inc()
            continue

        incident = _alert_to_incident(
            alert,
            payload.commonLabels,
            payload.commonAnnotations,
        )
        fingerprint = incident["alertmanager"]["fingerprint"]
        dedup_key = f"{fingerprint}|{alert.startsAt or payload.groupKey}"
        try:
            settings = load_data_source_settings()
            context = resolve_incident_context(incident, settings)
            incident = apply_context_to_incident(incident, context)
        except (DataSourceConfigError, IncidentContextError) as exc:
            metrics.ALERTS_RECEIVED.labels("invalid_context").inc()
            metrics.DATASOURCE_MAPPING_ERRORS.labels(
                "context",
                "context_error",
            ).inc()
            logger.warning(
                "Rejected alert %s because context is invalid: %s",
                incident["incident_id"],
                exc,
            )
            audit_incident = {
                **incident,
                "service": incident.get("service") or "unresolved",
                "environment": incident.get("environment") or "unresolved",
            }
            try:
                _save_alert_event(
                    raw_payload,
                    audit_incident,
                    dedup_key,
                    processing_status="rejected_context",
                    error_message=str(exc),
                )
            except Exception:
                logger.exception(
                    "Failed to persist rejected alert event %s",
                    incident["incident_id"],
                )
            skipped.append(
                {
                    "incident_id": incident["incident_id"],
                    "trace_id": incident["trace_id"],
                    "reason": "invalid_context",
                    "detail": str(exc),
                }
            )
            _broadcast(
                {
                    "type": "alert_rejected",
                    "incident_id": incident["incident_id"],
                    "trace_id": incident["trace_id"],
                    "reason": "invalid_context",
                    "message": str(exc),
                }
            )
            continue

        if fingerprint in _alert_running or dedup_key in _alert_seen:
            metrics.ALERTS_RECEIVED.labels("duplicate").inc()
            skipped.append(
                {
                    "incident_id": incident["incident_id"],
                    "trace_id": incident["trace_id"],
                    "reason": "already_running_or_duplicate",
                }
            )
            continue

        try:
            _save_alert_event(raw_payload, incident, dedup_key)
        except Exception as exc:
            metrics.ALERTS_RECEIVED.labels("persistence_error").inc()
            logger.exception(
                "Failed to persist alert event %s",
                incident["incident_id"],
            )
            skipped.append(
                {
                    "incident_id": incident["incident_id"],
                    "trace_id": incident["trace_id"],
                    "reason": "alert_persistence_failed",
                    "detail": str(exc),
                }
            )
            continue

        _alert_seen[dedup_key] = now
        _alert_running.add(fingerprint)
        metrics.ALERTS_RECEIVED.labels("accepted").inc()
        _broadcast(
            {
                "type": "alert",
                "incident_id": incident["incident_id"],
                "trace_id": incident["trace_id"],
                "service": incident["service"],
                "severity": incident["severity"],
                "environment": incident["environment"],
                "metric": incident["alert"]["metric"],
                "value": incident["alert"]["value"],
                "threshold": incident["alert"]["threshold"],
                "description": incident["alert"]["description"],
                "timestamp": incident["alert"]["timestamp"],
            }
        )
        threading.Thread(
            target=_run_alert_investigation,
            args=(incident, fingerprint),
            name=f"alert-investigation-{fingerprint[:8]}",
            daemon=True,
        ).start()
        started.append(
            {
                "incident_id": incident["incident_id"],
                "trace_id": incident["trace_id"],
                "service": incident["service"],
                "severity": incident["severity"],
            }
        )

    return {
        "ok": True,
        "status": "accepted",
        "started": started,
        "skipped": skipped,
    }


@app.get("/webhook/events")
async def alert_events(
    request: Request,
    user: str = Depends(get_current_user),
):
    """Stream Alertmanager events and AI investigation progress as SSE."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
    _alert_subscribers.add(queue)

    async def gen() -> AsyncIterator[str]:
        try:
            yield _sse(
                {
                    "type": "connected",
                    "message": "alert event stream ready",
                }
            )
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield _sse(event)
        finally:
            _alert_subscribers.discard(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/incidents/investigate/stream")
async def investigate_stream(
    incident_id: str = Query(...),
    user: str = Depends(get_current_user),
):
    """
    Run the pipeline in a background thread and stream every agent step
    to the client as Server-Sent Events.

    Event types: start, stage, plan, step, root_cause, draft,
                 critique, revise, report, error, done
    """
    try:
        load_incident(incident_id)  # Validate early
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))

    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def emit(event: Dict[str, Any]) -> None:
        # Pipeline runs in a worker thread; hop back onto the event loop
        # before putting into the asyncio queue (thread-safe handoff).
        loop.call_soon_threadsafe(queue.put_nowait, event)

    async def runner() -> None:
        started = time.time()
        metrics.INVESTIGATIONS_IN_PROGRESS.inc()
        try:
            result = await asyncio.to_thread(run_pipeline, incident_id, False, emit)
            _report_store[(user, incident_id)] = result
            _persist_report(result, user, emit)
            metrics.INVESTIGATIONS.labels("stream", "success").inc()
        except Exception as e:
            metrics.INVESTIGATIONS.labels("stream", "error").inc()
            emit({"type": "error", "message": str(e)})
        finally:
            metrics.INVESTIGATIONS_IN_PROGRESS.dec()
            metrics.INVESTIGATION_DURATION.labels("stream").observe(
                time.time() - started
            )
            emit({"type": "done"})

    task = asyncio.create_task(runner())

    async def gen() -> AsyncIterator[str]:
        try:
            yield _sse({"type": "start", "incident_id": incident_id})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"  # SSE comment: keeps proxies from timing out
                    continue
                yield _sse(event)
                if event.get("type") == "done":
                    break
        finally:
            task.cancel()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Report retrieval
# ---------------------------------------------------------------------------
@app.get("/incidents/{incident_id}/report")
def get_report(incident_id: str, user: str = Depends(get_current_user)):
    """Retrieve a report generated earlier in this session."""
    stored = _report_store.get((user, incident_id))
    if stored is None:
        stored = _report_store.get(("system", incident_id))
    if stored is None:
        raise HTTPException(
            status_code=404,
            detail=f"No report found for '{incident_id}'. Call POST /incidents/investigate first.",
        )
    return {
        "incident_id": incident_id,
        "report": stored["report"],
    }


@app.get("/incidents/reports")
def list_reports(
    keyword: str = Query("", max_length=64),
    source: str = Query("all", pattern="^(all|mine|system)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: str = Depends(get_current_user),
):
    """List historical reports (newest first); optional keyword filters
    incident_id / service / severity."""
    if source == "mine":
        where = "owner_username = %s"
        params: List[Any] = [user]
    elif source == "system":
        where = "owner_username = 'system'"
        params = []
    else:
        where = "(owner_username = %s OR owner_username = 'system')"
        params = [user]
    select = (
        "SELECT id, incident_id, service, severity, owner_username, "
        "DATE_FORMAT(created_at, '%%Y-%%m-%%d %%H:%%i:%%s') AS created_at "
        "FROM reports"
    )
    kw = keyword.strip()
    if kw:
        like = f"%{kw}%"
        where += (
            " AND (incident_id LIKE %s OR service LIKE %s OR severity LIKE %s)"
        )
        params.extend([like, like, like])

    total_rows = db.query(
        f"SELECT COUNT(*) AS total FROM reports WHERE {where}",
        tuple(params),
    )
    total = int(total_rows[0]["total"]) if total_rows else 0
    rows = db.query(
        select + f" WHERE {where} ORDER BY id DESC LIMIT %s OFFSET %s",
        tuple(params + [limit, offset]),
    )
    return {
        "reports": rows,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": offset + len(rows) < total,
        },
    }


@app.delete("/incidents/reports")
def delete_all_reports(user: str = Depends(get_current_user)):
    """Delete the current user's historical reports."""
    affected = db.execute(
        "DELETE FROM reports WHERE owner_username = %s",
        (user,),
    )
    return {"ok": True, "deleted": affected}


@app.post("/incidents/reports/batch-delete")
def delete_selected_reports(
    req: BatchDeleteReportsRequest,
    user: str = Depends(get_current_user),
):
    """Delete selected reports owned by the current user."""
    placeholders = ", ".join(["%s"] * len(req.ids))
    affected = db.execute(
        f"DELETE FROM reports WHERE id IN ({placeholders}) "
        "AND (owner_username = %s OR owner_username = 'system')",
        tuple(req.ids + [user]),
    )
    return {
        "ok": True,
        "requested": len(req.ids),
        "deleted": affected,
    }


def _load_visible_report(report_id: int, user: str) -> Dict[str, Any]:
    rows = db.query(
        "SELECT id, incident_id, service, severity, owner_username, payload, "
        "DATE_FORMAT(created_at, '%%Y-%%m-%%d %%H:%%i:%%s') AS created_at "
        "FROM reports WHERE id = %s "
        "AND (owner_username = %s OR owner_username = 'system')",
        (report_id, user),
    )
    if not rows:
        raise HTTPException(
            status_code=404,
            detail=f"No report with id {report_id}",
        )
    row = rows[0]
    try:
        payload = json.loads(row["payload"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Report {report_id} contains invalid JSON",
        ) from exc
    return {
        "id": row["id"],
        "incident_id": row["incident_id"],
        "service": row["service"],
        "severity": row["severity"],
        "owner_username": row["owner_username"],
        "created_at": row["created_at"],
        "payload": payload,
    }


@app.get("/incidents/reports/{rid}")
def get_report_by_id(rid: int, user: str = Depends(get_current_user)):
    """Retrieve one historical report by its run id."""
    return _load_visible_report(rid, user)


@app.get("/incidents/reports/{rid}/download")
def download_report(
    rid: int,
    user: str = Depends(get_current_user),
):
    """Download one visible report as a Markdown file."""
    report = _load_visible_report(rid, user)
    content = report["payload"].get("report")
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(
            status_code=404,
            detail=f"Report {rid} does not contain a downloadable report",
        )

    safe_incident = re.sub(
        r"[^A-Za-z0-9_.-]+",
        "-",
        str(report["incident_id"]),
    ).strip("-") or "report"
    safe_time = re.sub(
        r"[^0-9]+",
        "",
        str(report["created_at"]),
    )
    filename = f"sre-report-{safe_incident}-{safe_time or rid}.md"
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.delete("/incidents/reports/{rid}")
def delete_report_by_id(rid: int, user: str = Depends(get_current_user)):
    """Delete one visible report by its run id (permanent)."""
    affected = db.execute(
        "DELETE FROM reports WHERE id = %s "
        "AND (owner_username = %s OR owner_username = 'system')",
        (rid, user),
    )
    if not affected:
        raise HTTPException(status_code=404, detail=f"No report with id {rid}")
    return {"ok": True, "deleted_id": rid}


# Mount static assets last so /static/* never shadows API routes
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
