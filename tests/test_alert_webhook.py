import json

import pytest

from src.api import main


def _payload(fingerprint="fp-1", status="firing"):
    return {
        "version": "4",
        "groupKey": "{}:{alertname=\"HighLatency\"}",
        "status": status,
        "receiver": "sre-oncall-agent",
        "commonLabels": {
            "alertname": "HighLatency",
            "service": "checkout-service",
            "severity": "P1",
        },
        "commonAnnotations": {
            "summary": "Latency is high",
            "description": "P99 latency exceeded the threshold",
            "value": "8.3",
            "threshold": "1",
        },
        "alerts": [
            {
                "status": status,
                "labels": {"instance": "checkout-1"},
                "annotations": {},
                "startsAt": "2026-10-28T10:00:00Z",
                "fingerprint": fingerprint,
            }
        ],
    }


class RecordingThread:
    instances = []

    def __init__(self, *, target, args, name, daemon):
        self.target = target
        self.args = args
        self.name = name
        self.daemon = daemon
        self.started = False
        self.instances.append(self)

    def start(self):
        self.started = True


@pytest.fixture
def recorded_threads(monkeypatch):
    RecordingThread.instances = []
    monkeypatch.setattr(main.threading, "Thread", RecordingThread)
    monkeypatch.setattr(main, "_save_alert_event", lambda *_args, **_kwargs: None)
    return RecordingThread.instances


def test_webhook_rejects_invalid_token(client):
    response = client.post("/webhook/alert", json=_payload())
    assert response.status_code == 401


def test_webhook_starts_investigation_and_suppresses_duplicate(
    client, recorded_threads
):
    headers = {"X-Webhook-Token": main.WEBHOOK_TOKEN}

    first = client.post("/webhook/alert", json=_payload(), headers=headers)
    second = client.post("/webhook/alert", json=_payload(), headers=headers)

    assert first.status_code == 202
    assert len(first.json()["started"]) == 1
    assert second.json()["started"] == []
    assert second.json()["skipped"][0]["reason"] == "already_running_or_duplicate"
    assert len(recorded_threads) == 1
    assert recorded_threads[0].started is True


def test_webhook_ignores_resolved_alert(client, recorded_threads):
    response = client.post(
        "/webhook/alert",
        json=_payload(status="resolved"),
        headers={"X-Webhook-Token": main.WEBHOOK_TOKEN},
    )

    assert response.status_code == 202
    assert response.json()["started"] == []
    assert recorded_threads == []


def test_alert_conversion_preserves_alertmanager_context():
    payload = main.AlertmanagerPayload.model_validate(_payload())
    alert = payload.alerts[0]

    incident = main._alert_to_incident(
        alert,
        payload.commonLabels,
        payload.commonAnnotations,
    )

    assert incident["incident_id"] == "alert-fp-1"
    assert incident["service"] == "checkout-service"
    assert incident["severity"] == "P1"
    assert incident["alert"]["value"] == "8.3"
    assert incident["alertmanager"]["status"] == "firing"


def test_webhook_persists_raw_alert_payload_before_starting(
    client,
    recorded_threads,
    monkeypatch,
):
    captured = {}

    def capture(
        raw_payload,
        incident,
        dedup_key,
        processing_status="accepted",
        error_message=None,
    ):
        captured["raw_payload"] = raw_payload
        captured["incident"] = incident
        captured["dedup_key"] = dedup_key
        captured["processing_status"] = processing_status

    monkeypatch.setattr(main, "_save_alert_event", capture)

    response = client.post(
        "/webhook/alert",
        json=_payload(),
        headers={"X-Webhook-Token": main.WEBHOOK_TOKEN},
    )

    assert response.status_code == 202
    assert len(response.json()["started"]) == 1
    assert captured["raw_payload"]["commonLabels"]["service"] == "checkout-service"
    assert captured["incident"]["environment"] == "development"
    assert captured["incident"]["alert"]["metric"] == "http_request_duration_p99"
    assert captured["dedup_key"].startswith("fp-1|")
    assert captured["processing_status"] == "accepted"
    assert recorded_threads[0].started is True


def test_webhook_rejects_unmapped_service_in_live_mode(
    client,
    recorded_threads,
    monkeypatch,
):
    settings = main.load_data_source_settings()
    settings.mode = "live"
    monkeypatch.setattr(main, "load_data_source_settings", lambda: settings)
    captured = {}
    monkeypatch.setattr(
        main,
        "_save_alert_event",
        lambda raw, incident, dedup, **kwargs: captured.update(
            {
                "raw": raw,
                "incident": incident,
                "dedup": dedup,
                **kwargs,
            }
        ),
    )
    payload = _payload(fingerprint="fp-unknown")
    payload["commonLabels"]["service"] = "unknown-service"

    response = client.post(
        "/webhook/alert",
        json=payload,
        headers={"X-Webhook-Token": main.WEBHOOK_TOKEN},
    )

    assert response.status_code == 202
    assert response.json()["started"] == []
    assert response.json()["skipped"][0]["reason"] == "invalid_context"
    assert recorded_threads == []
    assert captured["incident"]["service"] == "unknown-service"
    assert captured["incident"]["environment"] == "unresolved"
    assert captured["processing_status"] == "rejected_context"
    assert "not mapped" in captured["error_message"]


def test_save_alert_event_persists_raw_and_normalized_payload(monkeypatch):
    statements = []

    def execute(sql, args=()):
        statements.append((sql, args))
        return 1

    monkeypatch.setattr(main.db, "execute", execute)
    payload = main.AlertmanagerPayload.model_validate(_payload())
    alert = payload.alerts[0]
    incident = main._alert_to_incident(
        alert,
        payload.commonLabels,
        payload.commonAnnotations,
    )
    settings = main.load_data_source_settings()
    context = main.resolve_incident_context(incident, settings)
    incident = main.apply_context_to_incident(incident, context)

    main._save_alert_event(
        payload.model_dump(mode="json"),
        incident,
        "fp-1|2026-10-28T10:00:00Z",
    )

    sql, args = statements[0]
    assert "INSERT INTO alert_events" in sql
    assert args[0] == incident["trace_id"]
    assert args[1] == "fp-1"
    assert args[2] == "fp-1|2026-10-28T10:00:00Z"
    assert json.loads(args[9])["commonLabels"]["service"] == "checkout-service"
    assert json.loads(args[10])["environment"] == "development"


def test_webhook_does_not_start_when_alert_event_persistence_fails(
    client,
    recorded_threads,
    monkeypatch,
):
    def fail(*_args, **_kwargs):
        raise RuntimeError("database offline")

    monkeypatch.setattr(main, "_save_alert_event", fail)

    response = client.post(
        "/webhook/alert",
        json=_payload(),
        headers={"X-Webhook-Token": main.WEBHOOK_TOKEN},
    )

    assert response.status_code == 202
    assert response.json()["started"] == []
    assert response.json()["skipped"][0]["reason"] == "alert_persistence_failed"
    assert recorded_threads == []


def test_persistence_failure_emits_warning(monkeypatch):
    events = []

    def fail(_result, _owner):
        raise RuntimeError("database offline")

    monkeypatch.setattr(main, "_save_report", fail)

    saved = main._persist_report(
        {"incident_id": "incident-1"},
        "test-user",
        emit=events.append,
    )

    assert saved is False
    assert events[0]["type"] == "persistence_warning"
