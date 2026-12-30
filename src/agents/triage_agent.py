import ast
import json
from typing import Callable, Dict, Any, List, Optional

from src.core.llm_client import HelloAgentsLLM
from src.datasources.config import (
    DataSourceConfigError,
    DataSourceSettings,
    load_data_source_settings,
)

EventCallback = Optional[Callable[[Dict[str, Any]], None]]

TRIAGE_PROMPT = """
You are a senior Site Reliability Engineer (SRE) responding to a production incident.
Your job is to create a concise, ordered investigation plan from the alert details below.

Each plan step should be ONE specific investigation action using ONE of these tools:
- log_search: search logs; query is JSON such as {{"text":"ERROR","level":"ERROR"}}
- metric_query: query a mapped metric; query is JSON such as {{"metric":"db_query_duration_p99_ms"}}. The metric name MUST be one of `available_metrics` listed in the alert details.
- host_check: read-only host health check (cpu_load, memory_usage, disk_usage, inode_usage, listening_ports, processes); query is JSON such as {{"check":"disk_usage"}}
- network_diag: bounded network check (dns_lookup, tcp_connect, routes, listening_ports); query is JSON such as {{"action":"tcp_connect","target":"prometheus","port":9090}}
- runbook_lookup: look up remediation steps by error pattern

The tools automatically scope service, environment, cluster, time range, and
data-source instance from the alert. Never invent those values, never emit raw
PromQL, and never pass shell commands or targets outside the allowlist.

For connection-pool, saturation, or latency alerts, do NOT stop at the alert
metric itself. Select related downstream/root-cause metrics from
`available_metrics` (such as DB query duration, request queue depth, and P99
latency) so the causal chain can be proven from evidence, not assumed.

Alert Details:
{alert_json}

Output a Python list of 4-6 investigation steps. Each step must be a dict with:
  {{"tool": "<tool_name>", "query": "<specific query string>", "reason": "<why this step>"}}

IMPORTANT: The "reason" field MUST be written in Simplified Chinese (简体中文).

Output ONLY the Python list, wrapped in ```python ... ```. No other text.

Example (for a connection-pool / latency alert):
```python
[
  {{"tool": "log_search", "query": "{{\"text\":\"ERROR\",\"level\":\"ERROR\"}}", "reason": "查找所有错误级别日志，识别故障模式"}},
  {{"tool": "metric_query", "query": "{{\"metric\":\"db_query_duration_p99_ms\"}}", "reason": "检查数据库查询耗时是否异常升高，定位上游根因"}},
  {{"tool": "metric_query", "query": "{{\"metric\":\"db_pool_active_connections\"}}", "reason": "量化数据库连接池占用情况"}},
  {{"tool": "metric_query", "query": "{{\"metric\":\"request_queue_depth\"}}", "reason": "检查请求排队是否因连接等待而累积"}},
  {{"tool": "metric_query", "query": "{{\"metric\":\"http_request_duration_p99\"}}", "reason": "量化对外 P99 延迟劣化"}},
  {{"tool": "runbook_lookup", "query": "high latency", "reason": "获取标准处置步骤"}}
]
```
"""


class TriageAgent:
    """
    Plan-and-Solve agent: generates an ordered investigation plan from an incident alert.

    This is the first stage of the pipeline. It takes the raw alert and produces
    a structured plan that the InvestigationAgent will execute step-by-step.
    """

    def __init__(
        self,
        llm: HelloAgentsLLM,
        emit: EventCallback = None,
        verbose: bool = True,
        settings: Optional[DataSourceSettings] = None,
    ):
        self.llm = llm
        self.emit = emit
        self.verbose = verbose
        if settings is None:
            try:
                settings = load_data_source_settings()
            except DataSourceConfigError:
                settings = None
        self.settings = settings

    def log(self, *args: Any) -> None:
        """仅 verbose 模式下向控制台输出调试信息，避免污染服务日志/触发编码错误。"""
        if self.verbose:
            print(*args)

    def run(self, incident: Dict[str, Any]) -> List[Dict[str, str]]:
        alert_summary = {
            "incident_id": incident["incident_id"],
            "service": incident["service"],
            "environment": incident.get("environment"),
            "cluster": incident.get("cluster"),
            "severity": incident["severity"],
            "labels": incident.get("labels", {}),
            "alert": incident["alert"],
            # Metric catalog from config/data_sources.yaml so the planner can
            # follow the causal chain instead of only querying the alert metric.
            "available_metrics": sorted(self.settings.metrics) if self.settings else [],
        }
        prompt = TRIAGE_PROMPT.format(alert_json=json.dumps(alert_summary, indent=2))
        messages = [{"role": "user", "content": prompt}]

        self.log("\n" + "=" * 60)
        self.log("🚨 STAGE 1: TRIAGE — Generating investigation plan")
        self.log("=" * 60)

        response = self.llm.think(messages=messages)
        plan = self._parse_plan(response)

        if plan:
            self.log(f"\n✅ Investigation plan ({len(plan)} steps):")
            for i, step in enumerate(plan, 1):
                self.log(f"   {i}. [{step['tool']}] {step['query']} — {step['reason']}")
        else:
            self.log("⚠️  Could not parse structured plan; using fallback plan.")
            plan = self._fallback_plan(incident)

        if self.emit:
            self.emit({"type": "plan", "steps": plan})

        return plan

    def _parse_plan(self, response: str) -> List[Dict[str, str]]:
        try:
            block = response.split("```python")[1].split("```")[0].strip()
            plan = ast.literal_eval(block)
            if isinstance(plan, list) and all(isinstance(s, dict) for s in plan):
                return plan
        except (IndexError, ValueError, SyntaxError):
            pass
        return []

    def _fallback_plan(self, incident: Dict[str, Any]) -> List[Dict[str, str]]:
        service = incident.get("service", "unknown")
        return [
            {"tool": "log_search",
             "query": '{"text":"ERROR","level":"ERROR"}',
             "reason": "Find all error-level log entries"},
            {"tool": "log_search",
             "query": '{"text":"CRITICAL","level":"CRITICAL"}',
             "reason": "Find critical-severity log entries"},
            {"tool": "metric_query",
             "query": json.dumps(
                 {"metric": incident.get("alert", {}).get("metric") or ""}
             ),
             "reason": "Check error rate trend over time"},
            {"tool": "runbook_lookup", "query": incident["alert"].get("description", "incident"),
             "reason": "Retrieve standard remediation steps"},
        ]
