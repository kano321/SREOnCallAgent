# 架构说明

## 系统定位

本项目是一个事故调查控制面，不负责运行被调查的业务负载。它接收 Prometheus 和 Alertmanager 产生的告警，按照版本化映射查询 Prometheus 时序和 Elasticsearch 日志，再结合 Runbook 证据调用大模型生成根因分析和复盘报告。`sample` 模式保留离线故障样例，`live` 模式不允许回退到样例数据。

```mermaid
flowchart TB
    subgraph 访问层
        浏览器[浏览器监控台]
        告警管理器[Alertmanager]
    end

    subgraph 应用层
        API[FastAPI 服务]
        认证[Bearer Token / HttpOnly Cookie]
        流水线[三阶段 Agent 流水线]
        SSE[SSE 事件分发]
        指标接口[/metrics 接口]
    end

    subgraph 数据层
        数据库[(MySQL)]
        故障数据[故障样例与 Runbook]
    end

    subgraph 外部依赖
        大模型[OpenAI 兼容模型]
        Elasticsearch[Elasticsearch / ELK]
    end

    subgraph 可观测性
        Prometheus
        Grafana
    end

    浏览器 --> 认证 --> API
    告警管理器 -->|带 Token 的 Webhook| API
    API --> 流水线
    流水线 --> 故障数据
    流水线 --> 大模型
    流水线 -->|query_range| Prometheus
    流水线 -->|_search| Elasticsearch
    API --> 数据库
    流水线 --> SSE --> 浏览器
    API --> 指标接口 --> Prometheus --> Grafana
    Prometheus --> 告警管理器
```

## 调查数据流

```mermaid
sequenceDiagram
    participant P as Prometheus
    participant A as Alertmanager
    participant API as FastAPI
    participant T as 分诊 Agent
    participant I as 调查 Agent
    participant R as 复盘 Agent
    participant DB as MySQL
    participant E as Elasticsearch

    P->>A: 告警进入 Firing 状态
    A->>API: POST /webhook/alert
    API->>API: 校验 Token、执行重复抑制
    API->>DB: 保存原始告警与标准化上下文
    API->>T: 生成调查计划
    T->>I: 输出结构化工具调用计划
    I->>P: Prometheus query_range
    I->>E: Elasticsearch _search
    I->>I: 归一化证据、无数据和查询错误
    I->>R: 传递证据和根因假设
    R->>R: 起草、评审、修订
    R-->>API: 返回 Markdown 格式 RCA 报告
    API->>DB: 持久化报告
    API-->>API: 通过 SSE 推送进度
```

## 主要组件

| 组件 | 职责 | 状态保存位置 |
|---|---|---|
| FastAPI | 认证、事故接口、Webhook、SSE 和指标接口 | 进程内存和 MySQL |
| Agent 流水线 | 制定计划、调查、反思并生成 RCA | 单次请求作用域 |
| MySQL | 用户、Token 哈希和按用户隔离的历史报告 | 持久化磁盘 |
| Prometheus | 采集应用和模拟业务指标 | 持久化时序数据 |
| Alertmanager | 将触发规则发送给应用 | 持久化通知状态 |
| Elasticsearch | 按服务、环境和时间范围查询日志 | 持久化日志索引 |
| Grafana | 展示服务健康、延迟和调查指标 | 持久化面板配置 |

## 关键可靠性设计

### 数据库启动重试

应用在 FastAPI 启动阶段初始化数据库结构。如果 MySQL 暂时未就绪，会按照配置进行有界重试。`/health` 只表示进程存活，`/ready` 才表示数据库可以正常使用。

这解决了两个问题：

- 数据库启动慢时，应用不会在模块导入阶段直接崩溃。
- Kubernetes 和 Docker 可以区分“进程活着”和“依赖已就绪”。

数据库访问通过连接池复用连接，连接池大小、获取阻塞策略和健康检查由环境变量控制。

### Webhook 幂等处理

每条告警使用 Alertmanager 指纹和 `startsAt` 组成去重键。正在调查的指纹和去重时间窗口内的重复告警会被跳过。

当前去重状态保存在进程内，因此部署基线保持单副本。多副本场景需要将这部分状态迁移到 Redis 或数据库。

### 真实数据源边界

原始 Alertmanager Payload 在启动调查前写入 `alert_events`。版本化配置
`config/data_sources.yaml` 完成服务到数据源、告警到指标、逻辑字段到 ELK 字段的映射。
工具请求统一包含服务、环境、集群、时间范围和 trace ID；响应统一包含 source、
query、time_range、data、summary、truncated、error_type、warnings 和 trace_id。

Prometheus 查询使用 `query_range` 并按最大点数动态调整 step。Elasticsearch 查询使用
bool filter 固定服务、环境和时间范围后再进行文本匹配。远程请求具有超时、重试和熔断；
成功数据进入 RCA 证据，无数据进入 `data_gaps`，连接或权限错误进入 `tool_errors`。

### LLM 请求重试

大模型客户端对网络错误、429、5xx 和空响应执行指数退避重试。认证错误、余额不足和模型配置错误不会重试。每次调查还受到总时间预算限制，避免长时间占用调查线程。

### 报告持久化失败

调查完成后，如果 MySQL 写入失败，当前进程内仍会保留报告，并向 SSE 客户端发送 `persistence_warning`。这样不会因为存储故障直接丢失已经消耗模型调用生成的调查结果。

### SSE 实时推送

浏览器和服务器只需要单向通信，因此选择 SSE 而不是 WebSocket。它的实现和运维成本更低，并能通过普通 HTTP Ingress。

Kubernetes Ingress 已关闭代理缓冲并放宽超时时间。服务端使用有界队列向订阅者分发事件，避免慢客户端阻塞调查线程。

## 安全边界

- 密码和安全问题答案使用 PBKDF2-SHA256 加盐哈希。
- Bearer Token 为随机值，数据库只保存 SHA-256 哈希并设置七天有效期。
- 浏览器登录时同时设置 HttpOnly、SameSite=Lax Cookie，SSE 默认通过 Cookie 鉴权。
- 旧 Token 查询参数默认关闭，仅在显式配置 `ALLOW_LEGACY_QUERY_TOKEN=true` 时兼容。
- Webhook 使用共享 Token 和常量时间比较。
- `incident_id` 只允许安全字符，并校验最终路径位于故障样例目录内。
- 应用容器使用 UID 999 运行，根文件系统只读。
- Kubernetes Secret 不提交到仓库，只保留示例模板。
- 手动调查报告按用户隔离，Alertmanager 自动报告使用共享的 `system` 所有者；删除系统报告会影响所有用户。

## 当前扩展限制

如果需要运行多个应用副本，应先将以下状态迁移到共享服务：

- 告警去重和运行状态迁移到 Redis。
- SSE 广播迁移到 Redis Pub/Sub 或消息队列。
- 会话报告交接改为 MySQL 或对象存储。

MySQL 也需要升级为高可用拓扑。在这些工作完成前，Kubernetes 部署明确保持单副本，不把演示架构包装成生产级高可用方案。


## 增量扩展组件（主机巡检 / 网络诊断 / 自动化 / 实验环境）

- **主机巡检（`host_check`）**：位于 [host_check_tool.py](../src/tools/host_check_tool.py)。`sample` 模式读取固定 fixture；`live` 模式复用 `PrometheusClient.query_range` 与 `config/data_sources.yaml` 中独立的 `host_metrics` 映射查询可选 `node-exporter` profile（不向主机指标注入 `service` 标签，不接受原始 PromQL 或 Shell 命令）。
- **网络诊断（`network_diag`）**：位于 [network_diag_tool.py](../src/tools/network_diag_tool.py)。默认非 root `python:3.12-slim` 容器内仅使用 Python 标准库提供 `dns_lookup`、`tcp_connect`、`routes`、`/proc/net/tcp` `listening_ports`，并强制目标/端口白名单与 DNS 解析后 IP 校验（防 DNS rebinding）。ICMP ping、traceroute 与 tcpdump 仅在 `docker/netlab/compose.yml` 的 `netlab` profile 容器中提供。
- **Ansible 受控封装**：`ansible/` 提供 `demo_exporter` 与 `nginx_proxy` 两个 role，[run_playbook.py](../scripts/run_playbook.py) 强制 playbook 白名单、默认 `--check`、显式 `--apply --confirm` 门禁与 JSONL 审计日志。
- **可选实验与只读适配**：`docker/netlab/`（4 个最小能力网络实验）、`docker/vpnlab/`（WireGuard/wg-easy 演示与手工 `wg0.conf.example`）、[vsphere.py](../src/datasources/vsphere.py)（默认关闭的只读 `pyvmomi` 封装与 [vsphere-guide.md](vsphere-guide.md) 术语对照）。
