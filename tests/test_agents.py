from types import SimpleNamespace

import pytest

from src.agents import pipeline
from src.agents.investigation_agent import InvestigationAgent
from src.agents.postmortem_agent import PostmortemAgent
from src.agents.triage_agent import TriageAgent
from src.core.llm_client import HelloAgentsLLM, LLMError, classify_llm_error
from src.datasources.contracts import (
    DataSourceResponse,
    DataSourceStatus,
)


class FakeLLM:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.messages = []

    def think(self, messages, temperature=0):
        self.messages.append(messages)
        return next(self.responses)


def test_triage_parses_python_plan_and_emits():
    events = []
    llm = FakeLLM(
        [
            """```python
[{"tool": "log_search", "query": "ERROR", "reason": "check errors"}]
```"""
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")

    plan = TriageAgent(llm, emit=events.append, verbose=False).run(incident)

    assert plan[0]["tool"] == "log_search"
    assert events == [{"type": "plan", "steps": plan}]


def test_triage_injects_available_metrics_and_causal_guidance():
    llm = FakeLLM(
        [
            """```python
[{"tool": "metric_query", "query": "{\\"metric\\":\\"db_query_duration_p99_ms\\"}", "reason": "检查数据库耗时"}]
```"""
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")

    TriageAgent(llm, verbose=False).run(incident)

    prompt = llm.messages[0][0]["content"]
    assert '"available_metrics"' in prompt
    assert "db_query_duration_p99_ms" in prompt
    assert "request_queue_depth" in prompt
    assert "http_request_duration_p99" in prompt
    assert "do NOT stop at the alert" in prompt
    assert "causal chain" in prompt


def test_triage_falls_back_when_model_output_is_invalid():
    llm = FakeLLM(["not a structured plan"])
    incident = pipeline.load_incident("db_pool_exhaustion")

    plan = TriageAgent(llm, verbose=False).run(incident)

    assert len(plan) == 4
    assert {step["tool"] for step in plan} == {
        "log_search",
        "metric_query",
        "runbook_lookup",
    }


def test_investigation_collects_evidence_and_finishes():
    events = []
    llm = FakeLLM(
        [
            "Thought: inspect logs\nAction: log_search[pool exhausted]",
            "Thought: evidence is sufficient\nAction: Finish[Missing database index]",
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = InvestigationAgent(
        llm,
        incident,
        str(pipeline.RUNBOOKS_DIR),
        emit=events.append,
        verbose=False,
    )

    findings = agent.run(
        [{"tool": "log_search", "query": "pool exhausted", "reason": "test"}]
    )

    assert findings["root_cause"] == "Missing database index"
    assert findings["evidence"][0]["tool"] == "log_search"
    assert findings["queries"][0]["status"] == "success"
    assert findings["data_gaps"] == []
    assert findings["tool_errors"] == []
    assert any(event["type"] == "root_cause" for event in events)


def test_investigation_skips_duplicate_tool_calls():
    llm = FakeLLM(
        [
            "Thought: first\nAction: log_search[ERROR]",
            "Thought: repeat\nAction: log_search[ERROR]",
            "Thought: done\nAction: Finish[conclusion]",
        ]
    )
    events = []
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = InvestigationAgent(
        llm,
        incident,
        str(pipeline.RUNBOOKS_DIR),
        emit=events.append,
        verbose=False,
    )

    agent.run([{"tool": "log_search", "query": "ERROR", "reason": "test"}])

    observations = [event["observation"] for event in events if event["type"] == "step"]
    assert any("already called this tool" in observation for observation in observations)


def test_investigation_records_data_gap_without_evidence():
    class NoDataTool:
        name = "log_search"
        description = "test"
        last_response = DataSourceResponse(
            source="elasticsearch:default",
            query="not found",
            time_range={"start": "a", "end": "b"},
            data=[],
            summary={"total_hits": 0},
            trace_id="trace-test",
            status=DataSourceStatus.NO_DATA,
        )

        def run(self, _query):
            return "no data"

    llm = FakeLLM(
        [
            "Thought: inspect logs\nAction: log_search[not found]",
            "Thought: no evidence\nAction: Finish[Unable to determine]",
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = InvestigationAgent(
        llm,
        incident,
        str(pipeline.RUNBOOKS_DIR),
        verbose=False,
    )
    agent.tools["log_search"] = NoDataTool()

    findings = agent.run(
        [{"tool": "log_search", "query": "not found", "reason": "test"}]
    )

    assert findings["evidence"] == []
    assert findings["data_gaps"][0]["source"] == "elasticsearch:default"
    assert findings["tool_errors"] == []


def test_investigation_records_tool_error_separately():
    class FailedTool:
        name = "metric_query"
        description = "test"
        last_response = DataSourceResponse.error(
            source="prometheus:default",
            query="query",
            request=None,
            error_type="timeout",
            message="timed out",
            trace_id="trace-test",
        )

        def run(self, _query):
            return "error"

    llm = FakeLLM(
        [
            "Thought: query metric\nAction: metric_query[query]",
            "Thought: data unavailable\nAction: Finish[Unable to determine]",
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = InvestigationAgent(
        llm,
        incident,
        str(pipeline.RUNBOOKS_DIR),
        verbose=False,
    )
    agent.tools["metric_query"] = FailedTool()

    findings = agent.run(
        [{"tool": "metric_query", "query": "query", "reason": "test"}]
    )

    assert findings["evidence"] == []
    assert findings["tool_errors"][0]["error_type"] == "timeout"


def test_postmortem_accepts_high_score():
    llm = FakeLLM(["draft report", '{"score": 9, "issues": [], "suggestions": []}'])
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = PostmortemAgent(llm, max_revisions=1, verbose=False)

    report = agent.run(
        incident,
        {
            "root_cause": "missing index",
            "evidence": [],
            "runbook_steps": [],
        },
    )

    assert report == "draft report"
    assert len(llm.messages) == 2


def test_postmortem_revises_low_score():
    llm = FakeLLM(
        [
            "draft report",
            '{"score": 7, "issues": ["missing timeline"], "suggestions": ["add it"]}',
            "revised report",
        ]
    )
    incident = pipeline.load_incident("db_pool_exhaustion")
    agent = PostmortemAgent(llm, max_revisions=1, verbose=False)

    report = agent.run(
        incident,
        {
            "root_cause": "missing index",
            "evidence": [],
            "runbook_steps": [],
        },
    )

    assert report == "revised report"


def test_classify_llm_error_handles_common_provider_failures():
    class ProviderError(Exception):
        def __init__(self, status_code):
            super().__init__("provider error")
            self.status_code = status_code

    assert classify_llm_error(ProviderError(401))["category"] == "auth_error"
    assert classify_llm_error(ProviderError(429))["category"] == "rate_limit"
    assert classify_llm_error(ProviderError(503))["category"] == "server_error"


class ProviderError(Exception):
    def __init__(self, status_code):
        super().__init__(f"provider error {status_code}")
        self.status_code = status_code


class FakeCompletions:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls = 0

    def create(self, **_kwargs):
        self.calls += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return iter(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=outcome),
                        )
                    ]
                )
            ]
        )


class FakeClient:
    def __init__(self, outcomes):
        self.chat = SimpleNamespace(completions=FakeCompletions(outcomes))
        self.timeouts = []

    def with_options(self, timeout):
        self.timeouts.append(timeout)
        return self


def _llm_with_outcomes(outcomes, monkeypatch):
    llm = HelloAgentsLLM(
        model="test-model",
        api_key="test-key",
        base_url="https://example.test/v1",
        timeout=5,
        verbose=False,
    )
    llm.client = FakeClient(outcomes)
    llm.max_retries = 2
    llm.retry_base_delay = 0
    monkeypatch.setattr("src.core.llm_client.time.sleep", lambda _seconds: None)
    return llm


def test_llm_retries_rate_limit_and_returns_content(monkeypatch):
    llm = _llm_with_outcomes([ProviderError(429), "OK"], monkeypatch)

    assert llm.think([{"role": "user", "content": "test"}]) == "OK"
    assert llm.client.chat.completions.calls == 2


def test_llm_does_not_retry_auth_error(monkeypatch):
    llm = _llm_with_outcomes([ProviderError(401), "SHOULD NOT RUN"], monkeypatch)

    with pytest.raises(LLMError) as exc:
        llm.think([{"role": "user", "content": "test"}])

    assert exc.value.category == "auth_error"
    assert llm.client.chat.completions.calls == 1


def test_llm_retries_empty_response(monkeypatch):
    llm = _llm_with_outcomes(["", "OK"], monkeypatch)

    assert llm.think([{"role": "user", "content": "test"}]) == "OK"
    assert llm.client.chat.completions.calls == 2


def test_llm_budget_exhaustion_is_explicit(monkeypatch):
    llm = _llm_with_outcomes(["unused"], monkeypatch)
    llm.request_budget = 0

    with pytest.raises(LLMError) as exc:
        llm.think([{"role": "user", "content": "test"}])

    assert exc.value.category == "budget_exhausted"
    assert llm.client.chat.completions.calls == 0


def test_investigation_archives_host_check_and_network_diag_responses():
    events = []
    llm = FakeLLM(
        [
            'Thought: check disk usage\nAction: host_check[{"check":"disk_usage"}]',
            'Thought: check tcp connectivity\nAction: network_diag[{"action":"tcp_connect","target":"prometheus","port":9090}]',
            "Thought: done\nAction: Finish[Root filesystem usage is high at 92.4%]",
        ]
    )
    incident = pipeline.load_incident("host_disk_full")
    agent = InvestigationAgent(
        llm,
        incident,
        str(pipeline.RUNBOOKS_DIR),
        emit=events.append,
        verbose=False,
    )

    findings = agent.run(
        [
            {"tool": "host_check", "query": '{"check":"disk_usage"}', "reason": "check disk"},
            {"tool": "network_diag", "query": '{"action":"tcp_connect","target":"prometheus","port":9090}', "reason": "check network"},
        ]
    )

    assert "host_check" in agent.tools
    assert "network_diag" in agent.tools
    assert {item["tool"] for item in findings["evidence"]} == {"host_check", "network_diag"}
    assert len(findings["queries"]) == 2
    assert any(e["type"] == "step" and "host_check" in str(e.get("action")) for e in events)
    assert any(e["type"] == "step" and "network_diag" in str(e.get("action")) for e in events)


def test_investigation_archives_new_tool_no_data_and_error_states():
    incident = pipeline.load_incident("host_disk_full")
    agent = InvestigationAgent(FakeLLM([]), incident, str(pipeline.RUNBOOKS_DIR), verbose=False)
    findings = {
        "evidence": [],
        "queries": [],
        "data_gaps": [],
        "tool_errors": [],
        "root_cause": "",
        "runbook_steps": [],
    }

    no_data_resp = DataSourceResponse(
        source="prometheus:node-exporter",
        query="cpu_load",
        time_range={"start": "", "end": ""},
        data=[],
        summary={"message": "no node_exporter data"},
        trace_id="t-1",
        status=DataSourceStatus.NO_DATA,
    )
    agent.tools["host_check"] = SimpleNamespace(
        name="host_check",
        description="host check",
        last_response=no_data_resp,
        run=lambda q: "[no_data]",
    )
    agent._execute_tool("host_check", '{"check":"cpu_load"}', findings)
    assert len(findings["data_gaps"]) == 1
    assert findings["data_gaps"][0]["tool"] == "host_check"

    err_resp = DataSourceResponse.error(
        source="local:network_diag",
        query="tcp_connect:8.8.8.8:443",
        request=None,
        error_type="allowlist_denied",
        message="blocked",
        trace_id="t-1",
    )
    agent.tools["network_diag"] = SimpleNamespace(
        name="network_diag",
        description="network diag",
        last_response=err_resp,
        run=lambda q: "[error]",
    )
    agent._execute_tool("network_diag", '{"action":"tcp_connect","target":"8.8.8.8","port":443}', findings)
    assert len(findings["tool_errors"]) == 1
    assert findings["tool_errors"][0]["tool"] == "network_diag"
    assert len(findings["queries"]) == 2
