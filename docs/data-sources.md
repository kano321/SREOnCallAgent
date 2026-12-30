# Real Data Sources

The investigation tools support two explicit modes:

- `sample`: reads the JSON fixtures in `data/incidents`. Use this for unit tests,
  notebooks, and offline demos.
- `live`: queries Prometheus and Elasticsearch using the service, environment,
  cluster, alert time, and metric resolved from the incident.

Production startup rejects `sample` mode when `APP_ENV=production`.
`live` mode never falls back to fixture data.

## Request Flow

```text
Alertmanager webhook
  -> alert_events raw JSON persistence
  -> context validation and mapping resolution
  -> investigation agent
  -> Prometheus /api/v1/query_range
  -> Elasticsearch /_search
  -> normalized evidence / data gaps / tool errors
  -> RCA report
```

Alert events are stored in MySQL table `alert_events`. The row contains the full
Alertmanager group payload, normalized incident JSON, fingerprint, trace ID,
processing status, and error details. Alerts that fail context validation are
also stored with `processing_status=rejected_context`; they never start an agent.

## Configuration

The versioned mapping file is `config/data_sources.yaml`. It defines:

- `service -> environment/cluster/namespace -> Prometheus and ELK instance`
- `alertname -> metric and default query text/window`
- `metric -> PromQL template`
- logical ELK field names

PromQL and Elasticsearch filters are generated from the mapping. The agent is
not allowed to switch service, environment, or tenant. Raw PromQL is disabled
unless `ALLOW_RAW_PROMQL=true`.

Prometheus scrape targets must expose or attach `service`, `environment`, and
`cluster` labels so the generated selectors cannot cross environment boundaries.

Important environment variables:

`PROMETHEUS_TIMEOUT_SECONDS` and `ELK_TIMEOUT_SECONDS` control the read timeout;
the corresponding `*_CONNECT_TIMEOUT_SECONDS` values control connection setup.

```dotenv
DATA_SOURCE_MODE=live
DEFAULT_ENVIRONMENT=production
DEFAULT_CLUSTER=prod-a
PROMETHEUS_URL=https://prometheus.example.com
PROMETHEUS_USERNAME=
PROMETHEUS_PASSWORD=
PROMETHEUS_TOKEN=
PROMETHEUS_TENANT_ID=
PROMETHEUS_TIMEOUT_SECONDS=8
PROMETHEUS_CONNECT_TIMEOUT_SECONDS=5
PROMETHEUS_MAX_RETRIES=1
PROMETHEUS_CA_CERT_PATH=
PROMETHEUS_CLIENT_CERT_PATH=
PROMETHEUS_CLIENT_KEY_PATH=
ELK_URL=https://elasticsearch.example.com
ELK_INDEX=sre-logs-*
ELK_USERNAME=
ELK_PASSWORD=
ELK_API_KEY=
ELK_TENANT_ID=
ELK_TIMEOUT_SECONDS=8
ELK_CONNECT_TIMEOUT_SECONDS=5
ELK_MAX_RETRIES=1
ELK_CA_CERT_PATH=
ELK_CLIENT_CERT_PATH=
ELK_CLIENT_KEY_PATH=
ALLOW_RAW_PROMQL=false
LOG_QUERY_MAX_RESULTS=100
LOG_QUERY_MAX_CHARACTERS=12000
```

Store credentials and certificate files in Kubernetes Secrets, not in the
mapping ConfigMap or source control. The `*_CERT_PATH` variables point to
certificate files mounted from a Secret into the pod.

## Default ELK Fields

| Logical field | Default Elasticsearch field |
|---|---|
| timestamp | `@timestamp` |
| service | `service.name` |
| environment | `environment` |
| cluster | `cluster` |
| namespace | `kubernetes.namespace` |
| pod | `kubernetes.pod.name` |
| container | `kubernetes.container.name` |
| level | `log.level` |
| message | `message` |
| trace ID | `trace.id` |
| host | `host.name` |
| exception | `error.stack_trace` |

If the production index uses different names, edit only the `elasticsearch.fields`
section in `config/data_sources.yaml`.

## Safety Limits

- Metric queries use a bounded alert-centered time range.
- The effective step is increased so one series cannot exceed `max_points`.
- Returned series are capped by `max_series`.
- Log queries always filter service, environment, optional cluster/namespace,
  and time range before text matching.
- Log results are capped by count and total character count.
- Passwords, bearer tokens, API keys, cookies, and mainland China mobile numbers
  are redacted before logs enter model context.
- Connection failures, authorization errors, timeouts, rate limits, invalid
  queries, no-data results, and truncation have distinct statuses and metrics.
- Remote calls use bounded retries and a circuit breaker.

## Local ELK

`docker compose` starts Elasticsearch on `http://localhost:9201` and Kibana on
`http://localhost:5601`. The host port is `9201` to avoid common conflicts with
locally installed services. Containers continue to use
`http://elasticsearch:9200`.

The one-shot `elk-seed` service installs `docker/elasticsearch/index-template.json`
and creates logs relative to the current time.

Run a live local setup:

```dotenv
DATA_SOURCE_MODE=live
PROMETHEUS_URL=http://localhost:9090
ELK_URL=http://localhost:9201
ELK_INDEX=sre-logs-*
```

Then start the stack:

```powershell
docker compose up -d --build
```

## Tests

Unit tests do not require external services:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Integration tests require local Prometheus and Elasticsearch:

```powershell
docker compose up -d elasticsearch
docker compose run --rm elk-seed
docker compose up -d --no-deps demo-exporter prometheus
$env:RUN_INTEGRATION_TESTS="1"
$env:PROMETHEUS_URL="http://localhost:9090"
$env:ELK_URL="http://localhost:9201"
.\.venv\Scripts\python.exe -m pytest tests/test_live_integration.py -q
```

## Production Checklist

1. Set `APP_ENV=production` and `DATA_SOURCE_MODE=live`.
2. Replace every development service mapping with production namespace, cluster,
   Prometheus, and Elasticsearch identifiers.
3. Configure read-only data-source credentials through Secrets.
4. Verify the ELK index template or field mapping before enabling investigations.
5. Test an Alertmanager webhook end to end and verify `alert_events`,
   `findings.evidence`, `findings.data_gaps`, and `findings.tool_errors`.
6. Confirm dashboard alerts for data-source latency, failure, no-data, truncation,
   and mapping errors.


## 主机级指标映射（`host_metrics`）

`node_exporter` 采集的主机指标不含 `service` 标签，因此不能直接复用 `metrics` 段的 `service="{{service}}"` 模板。仓库在 `config/data_sources.yaml` 中新增了独立的 `host_metrics` 映射段（固定检查项白名单：`cpu_load`、`memory_usage`、`disk_usage`、`inode_usage`、`listening_ports`、`processes`）：

- 主 `docker-compose.yml` 默认栈**不启动** `node-exporter`，启用方式：`docker compose --profile node-exporter up -d`（同时启动 `host-inventory` 采集容器）。
- `docker/prometheus.yml` 已预置 `node-exporter` scrape job（`node-exporter:9100`）。
- `node-exporter` 通过 `--path.rootfs=/host`、`--path.procfs=/host/proc`、`--path.sysfs=/host/sys` 读取宿主机 `/proc` 与 `/sys`，因此 CPU、内存、磁盘、网络与进程指标均为宿主机视角，无需 `network_mode: host`。
- `listening_ports` 与 `processes` 由只读采集容器 `docker/host_inventory/collector.py` 定时解析宿主机 `/proc/net/tcp{,6}` 与 `/proc/<pid>/stat`，以 Prometheus textfile 格式写入共享卷，再由 `node-exporter` 的 textfile collector 暴露为 `node_listening_port{addr,port,proto}` 与 `node_process_info{comm,pid,cpu_percent,mem_percent}`。两者在 `sample` 与 `live` 模式下语义一致（真实端口清单与 Top 进程列表）。
- 采集限制：默认最多 20 个监听端口、Top 10 进程（可通过 `HOST_INVENTORY_MAX_PORTS`、`HOST_INVENTORY_MAX_PROCESSES`、`HOST_INVENTORY_INTERVAL_SECONDS` 调整）；不采集完整命令行，避免密钥通过 label 泄露；`host_check` 对这两项使用更大的 `max_series=50` 与 `render_text(max_items=50)`。
- 未启动该 profile 或 Prometheus 无对应样本时，`host_check` 在 `live` 模式下稳定返回 `NO_DATA` 并给出启用说明，**不会回退到 fixture 数据**。
- 可通过 `HOST_CHECK_ALLOWED_INSTANCES` 限制允许查询的 `instance` 标签白名单。
