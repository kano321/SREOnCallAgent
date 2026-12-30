# Linux 虚拟机部署与 live 口径验收手册

> 适用环境：Ubuntu 22.04 / 24.04 LTS、Debian 12，**或 Rocky Linux 9 / RHEL 9 系**虚拟机，Docker Compose v2。
> 口径：以 **live 模式** 为主（真实 Prometheus / Elasticsearch / node-exporter），`sample` 仅用于离线单测兜底。
> 说明：本手册对应**当前仓库代码**，已包含 A2 主机清单采集（真实监听端口与 Top 进程）。netlab 与 Ansible 的已知限制见 §7。

---

## 0. 虚拟机规格与端口规划

| 项目 | 建议 |
|---|---|
| 系统 | Ubuntu 22.04 / 24.04 LTS、Debian 12，或 Rocky Linux 9（64 位） |
| CPU / 内存 / 磁盘 | ≥ 4 vCPU / **≥ 8 GB 内存（推荐 12–16 GB）** / ≥ 50 GB |
| 网络 | 桥接或 NAT 均可，需能访问外网拉镜像和调用 LLM API |

默认栈会占用以下宿主端口，确认未被占用：

```
3307(MySQL)  8000(应用)  8001(demo-exporter)  9090(Prometheus)
9093(Alertmanager)  9201(Elasticsearch)  5601(Kibana)  3000(Grafana)
9100(node-exporter，仅 profile 启用时)
```

可选实验：`51820/udp`、`51821`(vpnlab)、`172.28.10.0/24` 与 `172.28.20.0/24`(netlab)。

---

## 1. 安装 Docker 与前置内核参数

先确认系统再选分支（**不要混用 `apt` 和 `dnf`**）：

```bash
cat /etc/os-release | head -5
```

- 出现 `ID=ubuntu` / `ID=debian` → 执行 **§1A**
- 出现 `ID=rocky` / `ID=rhel` / `ID=centos` → 执行 **§1B**
- 最后 **§1C** 两种系统都要做

项目应用镜像基于 `python:3.12-slim` / `python:3.12-alpine` 构建，**与宿主机发行版无关**。

### 1A. Ubuntu / Debian

```bash
# 更新系统并安装基础工具
sudo apt update && sudo apt upgrade -y
sudo apt install -y ca-certificates curl git vim jq python3 python3-pip

# 安装 Docker 官方仓库
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
  | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin

# 当前用户免 sudo 执行 docker（需重新登录生效）
sudo usermod -aG docker "$USER"
newgrp docker

# 验证
docker --version
docker compose version
```

防火墙（ufw）：

```bash
sudo ufw allow 8000,9090,9093,9201,5601,3000,9100/tcp
# 或内网演示：sudo ufw disable
```

### 1B. Rocky Linux 9 / RHEL 9 系

```bash
# 更新系统并安装基础工具
sudo dnf -y update
sudo dnf -y install ca-certificates curl git vim jq python3 python3-pip

# 卸载可能冲突的旧包（如有）
sudo dnf -y remove docker docker-client docker-client-latest docker-common \
  docker-latest docker-latest-logrotate docker-logrotate docker-engine || true

# 安装 Docker 官方仓库（Rocky 与 CentOS Stream 9 兼容，复用 centos repo）
sudo dnf -y install dnf-plugins-core
sudo dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf -y install docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker

# 当前用户免 sudo 执行 docker（需重新登录生效）
sudo usermod -aG docker "$USER"
newgrp docker

# 验证
docker --version
docker compose version
```

防火墙（firewalld）与 SELinux：

```bash
# 放行演示端口
sudo firewall-cmd --permanent --add-port=8000/tcp --add-port=9090/tcp \
  --add-port=9093/tcp --add-port=9201/tcp --add-port=5601/tcp \
  --add-port=3000/tcp --add-port=9100/tcp
sudo firewall-cmd --reload
# 或内网演示：sudo systemctl disable --now firewalld

# SELinux 默认 Enforcing 时，node-exporter / host-inventory 只读挂载宿主机 / 可能被拒。
# 演示虚拟机建议切 permissive（不要对 / 挂载加 :z 重标记整个文件系统）：
sudo setenforce 0
# 需永久生效：编辑 /etc/selinux/config 设 SELINUX=permissive 后重启
```

> Rocky 9 自带 Python 3.9；Docker Compose 部署不依赖宿主机 Python。若要在宿主机直接跑 `pytest` 或 `scripts/run_playbook.py`，需另装 Python 3.10+（如 `sudo dnf install -y python3.11 python3.11-pip`）。

### 1C. 通用内核参数（两种系统都要做）

Elasticsearch 需要调整内核参数：

```bash
echo "vm.max_map_count=262144" | sudo tee /etc/sysctl.d/99-elasticsearch.conf
sudo sysctl --system
```

国内网络拉镜像慢时，可配置镜像加速（按实际可用源替换）：

```bash
sudo tee /etc/docker/daemon.json <<'EOF'
{
  "registry-mirrors": ["https://docker.m.daocloud.io"]
}
EOF
sudo systemctl restart docker
```

---

## 2. 把项目放到虚拟机

任选一种方式，目标目录例如 `/home/$USER/SREOnCallAgent`：

```bash
# 方式 A：从 Git 克隆
git clone <你的仓库地址> ~/SREOnCallAgent

# 方式 B：从 Windows 拷（在 Windows PowerShell 执行，替换为虚拟机 IP 和用户名）
# scp -r E:\study\langchain\SREOnCallAgent user@<虚拟机IP>:~/
```

**从 Windows 拷过来的必做一步：修复 CRLF 换行**，否则 `check.sh` 会报 `\r: not found`：

```bash
cd ~/SREOnCallAgent
find . -name "*.sh" -type f -exec sed -i 's/\r$//' {} +
```

---

## 3. 配置 `.env`（live 口径）

**不要直接把 Windows 上的 `.env` 原样拷过来**（里面含真实 API Key 和 UTF-8 BOM）。在虚拟机上新建：

```bash
cd ~/SREOnCallAgent
cp .env.example .env
vim .env
```

至少改这几行：

```dotenv
LLM_API_KEY=你的OpenAI兼容APIKey
LLM_BASE_URL=https://api.deepseek.com      # 或 https://api.groq.com/openai/v1 等
LLM_MODEL_ID=deepseek-flash                # 与上面服务商的模型名一致

DATA_SOURCE_MODE=live
WEBHOOK_TOKEN=change-this-token
APP_ENV=development
GRAFANA_ADMIN_USER=admin
GRAFANA_ADMIN_PASSWORD=admin
```

关键说明：
- `DATA_SOURCE_MODE=live` 是主口径；`APP_ENV=production` 会强制要求 `live`，开发演示用 `development` 即可。
- 容器内的 `PROMETHEUS_URL` 和 `ELK_URL` 在 `docker-compose.yml` 中已写死为 `http://prometheus:9090`、`http://elasticsearch:9200`，**.env 里的 localhost 只影响宿主机本地跑 Python**，不用改。
- 即使 LLM Key 无效，应用也能启动并保持健康；只有真正发起事故调查时才会调用模型。

---

## 4. 启动主栈 + node-exporter（live 必需）

```bash
cd ~/SREOnCallAgent
docker compose --profile node-exporter up -d --build
docker compose ps
```

`--profile node-exporter` 必须带上：默认 9 个服务不包含 `node-exporter` 和 `host-inventory`，不带它时 `host_check` 在 live 下恒为 `NO_DATA`（且不会回退 fixture）。

等待所有服务健康（首次启动需拉镜像并初始化 ES/MySQL，约 2–5 分钟）：

```bash
docker compose ps --format "table {{.Service}}\t{{.Status}}"
```

全部显示 `healthy`（或 `elk-seed` 显示 `Exited (0)`）后继续。

---

## 5. 部署验证清单（逐条打勾）

### 5.1 应用健康端点

```bash
curl -s http://127.0.0.1:8000/health   # {"status":"ok"}
curl -s http://127.0.0.1:8000/ready    # {"status":"ready"}（数据库未就绪时返回 503）
curl -s http://127.0.0.1:8000/metrics | head -20
```

### 5.2 真实数据源是否抓到样本

```bash
# Prometheus 目标列表：确认 app、demo-exporter、node-exporter 三个 job 都是 UP
curl -s http://127.0.0.1:9090/api/v1/targets | jq '.data.activeTargets[] | {job:.labels.job, health:.health}'

# 应有 node_load1 / node_filesystem_* 样本
curl -sG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=node_load1' | jq '.data.result | length'

# A2 主机清单：应看到真实监听端口与 Top 进程
curl -s http://127.0.0.1:9100/metrics | grep -E 'node_listening_port|node_process_info' | head -20

# Elasticsearch 日志种子是否写入
curl -s http://127.0.0.1:9201/_cat/indices?v
```

若 `node-exporter` 不是 UP，重启它并等一个抓取周期（5s）：

```bash
docker compose --profile node-exporter restart node-exporter prometheus
```

### 5.3 访问地址

| 服务 | 地址 |
|---|---|
| Web 监控台 | `http://<虚拟机IP>:8000` |
| OpenAPI 文档 | `http://<虚拟机IP>:8000/docs` |
| Prometheus | `http://<虚拟机IP>:9090` |
| Alertmanager | `http://<虚拟机IP>:9093` |
| Elasticsearch | `http://<虚拟机IP>:9201` |
| Kibana | `http://<虚拟机IP>:5601` |
| Grafana | `http://<虚拟机IP>:3000`（`admin/admin`） |
| demo-exporter | `http://<虚拟机IP>:8001/metrics` |

### 5.4 Grafana 主机硬件看板

`docker/grafana/dashboards/sre-host-inventory.json` 由 Grafana file provisioning 自动加载（目录只读挂载），刷新页面后在「SRE On-Call」文件夹下选择 **SRE Host Inventory**，包含 8 个面板：

- 4 个实时指标卡：CPU Load (1m)、Memory Usage、Disk Usage、Inode Usage（宿主机视角，阈值 75% 黄 / 90% 红）；
- 2 个趋势图：CPU & Memory Trend、Disk & Inode Trend；
- 2 个清单表：Host Listening Ports（`node_listening_port`）、Host Top Processes（`node_process_info`），由 `host-inventory` 采集器写入 textfile collector。

**前提**：必须带 `--profile node-exporter` 启动（见 §5.1），否则该看板全为 `No data`——这是预期行为，说明主机采集器未启用。若启动 profile 后仍未出现看板，执行 `docker compose --profile node-exporter restart grafana` 让 provisioning 重新扫描目录。

---

## 6. 按 live 口径演示主链路

### 6.1 Web 界面（推荐）

1. 打开 `http://<虚拟机IP>:8000/login.html`，注册账号并设置安全问题。
2. 选择故障样例 **`host_disk_full`**（主机磁盘满），点击「开始调查」。
3. 观察三段 SSE：
   - `plan`：Triage 计划中出现 `host_check`、`network_diag`；
   - `step`：ReAct 的 Action / Observation 中 `host_check` 出现 `[success] prometheus:default`，`network_diag` 出现 `[success]` 及 `latency_ms`；
   - `report`：Reflection 产出根因报告。
4. 在「历史报告」中打开该报告，确认 `findings.evidence` 收录了 `host_check` 与 `network_diag` 的 live 证据。

### 6.2 命令行验证（可选）

```bash
# 登录取 token
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"你的用户名","password":"你的密码"}' | jq -r .access_token)

# 列出四个事故样例
curl -s http://127.0.0.1:8000/incidents/fixtures -H "Authorization: Bearer $TOKEN"

# 同步执行完整调查（耗时约 20–40 秒，取决于 LLM）
curl -s -X POST http://127.0.0.1:8000/incidents/investigate \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"incident_id":"host_disk_full"}' | jq '{root_cause, evidence_count: (.findings.evidence|length)}'
```

### 6.3 手动验证 live 安全分支（不起额外服务）

```bash
cd ~/SREOnCallAgent
DATA_SOURCE_MODE=live python3 - <<'PY'
import json
from src.tools.host_check_tool import HostCheckTool
from src.tools.network_diag_tool import NetworkDiagTool
inc = json.load(open('data/incidents/host_disk_full.json', encoding='utf-8'))
h, n = HostCheckTool(inc), NetworkDiagTool(inc)
cases = [
    ('host_check disk_usage', h, '{"check":"disk_usage"}'),
    ('host_check 拒绝原始 PromQL', h, '{"check":"disk_usage","query":"up"}'),
    ('network_diag 拒绝外部目标', n, '{"action":"tcp_connect","target":"evil.example.com","port":22}'),
]
for label, tool, q in cases:
    r = tool.run(q)
    print(label, '->', tool.last_response.status.value, tool.last_response.error_type)
PY
```

预期：`disk_usage` 为 `success`（前提是 node-exporter 已 UP），其余两条为 `error` / `mapping_error`、`allowlist_denied`。

### 6.4 A2 已落地的主机清单能力与剩余限制

已实现（A2）：
- `node-exporter` 新增 `--path.procfs=/host/proc`、`--path.sysfs=/host/sys` 与 textfile collector，CPU、内存、磁盘、网络、进程均为宿主机视角，且不依赖 `network_mode: host`（Prometheus 仍通过 `node-exporter:9100` 抓取）。
- 同 profile 启动只读容器 `host-inventory`（`docker/host_inventory/collector.py`），定时解析 `/host/proc/net/tcp{,6}` 与 `/host/proc/<pid>/stat`，写入 `node_listening_port` 与 `node_process_info` 两个 textfile 指标。
- `host_check` 的 `listening_ports`、`processes` 在 live 下返回真实端口清单与 Top 进程（含 CPU/内存占比），与 sample fixture 语义一致；`max_series` 为 50。

验证方式：

```bash
curl -s http://127.0.0.1:9100/metrics | grep -E 'node_listening_port|node_process_info'
docker compose logs --tail=20 host-inventory
```

剩余限制：
1. 采集上限默认 20 个监听端口、Top 10 进程，可用 `HOST_INVENTORY_MAX_PORTS`、`HOST_INVENTORY_MAX_PROCESSES`、`HOST_INVENTORY_INTERVAL_SECONDS` 调整；不采集完整命令行，避免密钥泄露。
2. `docker-compose.yml` 默认 `DATA_SOURCE_MODE: ${DATA_SOURCE_MODE:-sample}`，但 `.env` 中的 `live` 会覆盖它；若要改成默认 live，把这一行改为 `:-live`。
3. 在 Windows Docker Desktop 上 `/` 挂载的是 WSL2 Linux VM 的根目录，看到的是 VM 视角；真正的宿主机视角需在 Linux 虚拟机/服务器上验收。

### 6.5 自动告警闭环（主演示，推荐）

左侧「事故选择」只是手动测试/复现入口；真正的自动主线是 **Prometheus 规则 → Alertmanager → `/webhook/alert` → 后台 AI 调查 → 报告落库**，前端已订阅 `/webhook/events`，会自动弹出实时调查卡片。

1. 打开监控台，确认顶部显示「● 告警流已连接」。
2. 在虚拟机注入一次真实故障（`checkout` 为「DB 慢查询 → 连接池耗尽」级联故障）：

```bash
curl -X POST http://127.0.0.1:8001/control/inject \
  -H 'Content-Type: application/json' \
  -d '{"service":"checkout-service","profile":"checkout","duration_seconds":600}'
```

3. 等约 40–60 秒（抓取 5s + 规则 `for: 30s` + Alertmanager 分组 + AI 调查），页面应**自动弹出「🚨 自动告警」卡片**，依次显示 plan、step、root_cause、report，完成后自动展开复盘报告；「历史报告」中也会新增一条「系统」来源的报告。
4. 核对后台状态与报告：

```bash
docker compose exec mysql mysql -usre -psre_dev_password sre_agent \
  -e "SELECT incident_id, service, processing_status, error_message FROM alert_events ORDER BY received_at DESC LIMIT 5;"
```

`processing_status=accepted` 表示 AI 调查仍在进行中；完成后变为 `completed`，失败变为 `failed` 并写入 `error_message`。若页面没弹卡片但状态已 `completed`，说明打开页面时调查已结束，去「历史报告」查看即可（历史事件不会重播）。

对 `checkout` 故障，一份准确的报告应同时查询 `db_query_duration_p99_ms`、`db_pool_active_connections`、`request_queue_depth`、`http_request_duration_p99`，给出「DB 慢查询 → 连接池耗尽 → 请求排队 → P99 升高」的完整因果链，而不是只复述告警指标本身。`duration_seconds` 默认已设为 600 秒，保证 AI 调查期间故障仍在持续，能看到恢复对比。

5. 测完清场：

```bash
curl -X POST http://127.0.0.1:8001/control/reset
```

---

## 7. 可选模块（按需，默认不随主栈启动）

### 7.1 netlab 四类网络实验

```bash
cd ~/SREOnCallAgent
docker compose -f docker/netlab/compose.yml --profile netlab up -d
for lab in tcpdump dhcp ospf iptables; do
  echo "=== $lab ==="
  bash docker/netlab/$lab/check.sh
done
# 清理
docker compose -f docker/netlab/compose.yml --profile netlab down -v
```

Linux 上通常 4 个都能跑；若 `dhcp`/`iptables` 首次 FAIL，是运行时 `apk add ... || true` 的安装竞态，等 10 秒重跑即可（彻底修法是构建期预装）。若 `ospf` 报 `Address already in use`，把 `docker/netlab/compose.yml` 的 `172.28.10.0/24`、`172.28.20.0/24` 换成 `172.30.10.0/24`、`172.30.20.0/24` 后 `down -v` 重建。

### 7.2 Ansible 受控变更

宿主机可不装 Ansible，用一次性 controller 容器：

```bash
cd ~/SREOnCallAgent
# 演习（--check）
docker run --rm -v "$(pwd)":/workspace -w /workspace/ansible \
  cytopia/ansible:latest-tools \
  ansible-playbook -i inventory.ini playbooks/site.yml --check

# 若通过受控封装脚本记录审计日志（需宿主机有 ansible-playbook）
python3 scripts/run_playbook.py site
python3 scripts/run_playbook.py site --apply --confirm
cat output/ansible_audit.log
```

注意：`playbooks/site.yml` 为 `become: false`，`nginx_proxy` 默认写 `/etc/nginx/conf.d`，`demo_exporter` 默认写 `/opt/sre-demo`；一次性容器内可写，但宿主机非 root 执行会失败。验收标准是 `output/ansible_audit.log` 出现 `check` 与 `apply` 两条 `status: ok`。

### 7.3 vpnlab 与 vSphere

- `docker/vpnlab/`：需宿主机内核 WireGuard 模块与 `NET_ADMIN`/`SYS_MODULE`，仅作学习演示；`WG_HOST` 需设为虚拟机 IP，并生成 bcrypt `WG_PASSWORD_HASH`。
- `src/datasources/vsphere.py`：只读 adapter，默认关闭，不接 ReAct 工具集，无需部署。

---

## 8. 日常运维与排错

```bash
# 查看实时日志
docker compose logs -f app
docker compose logs --tail=50 prometheus elasticsearch

# 重启单个服务 / 全部重建
docker compose restart app
docker compose --profile node-exporter up -d --build

# 停止（保留数据卷）
docker compose --profile node-exporter down

# 彻底清理（含 MySQL / ES / Prometheus / Grafana 数据卷，不可恢复）
docker compose --profile node-exporter down -v
```

| 症状 | 原因与处理 |
|---|---|
| `elasticsearch` 反复退出 | `vm.max_map_count` 太小或内存不足；执行第 1 节 sysctl，虚拟机内存建议 ≥ 8 GB |
| `app` 一直 `unhealthy` | 看 `docker compose logs app`；多为 MySQL/ES 尚未就绪，等待依赖健康检查通过 |
| 端口被占用 | `ss -lntp \| grep -E '8000\|9090\|9201\|3307'`，停掉冲突进程或改 compose 映射 |
| 调查报 LLM 401/超时 | 核对 `.env` 的 `LLM_API_KEY` / `BASE_URL` / `MODEL_ID`；用 `curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/llm/check` 检查 |
| `host_check` 恒 `NO_DATA` | 未带 `--profile node-exporter`，或 Prometheus 尚未抓到 `node_*` 样本；按 5.2 检查 targets |
| Rocky 上 `node-exporter` / `host-inventory` 读不到 `/host/proc` | SELinux Enforcing 拦截；按 §1B 执行 `sudo setenforce 0`（不要给 `/` 挂载加 `:z`） |
| `check.sh` 报 `\r: not found` | Windows 传入的 CRLF；执行第 2 节的 `sed -i 's/\r$//'` |
| `service 'xxx' is not mapped` / `mapping_error` | 新服务或新指标未登记；按 §9 补 YAML 映射后重启 `app` |
| 从外网访问不到页面 | 检查虚拟机 IP、ufw / firewalld 防火墙和云/VMware 网络模式 |

---

## 9. 新增告警类型（扩展新服务 / 新指标）

Agent 的推理不挑告警类型，但 `live` 模式的数据查询与处置建议是配置驱动的。新增告警**不用改 Python 代码**，按下面 5 步补配置即可（完整示例与字段说明见 `docs/data-sources.md` 的「扩展新告警类型」）：

1. **`config/data_sources.yaml` → `services`**：登记新服务的 `environment`、`cluster`、`namespace`、`prometheus`、`elasticsearch`。未登记会以 `rejected_context` 落库并拒绝启动 Agent（`service 'xxx' is not mapped`）。
2. **`config/data_sources.yaml` → `metrics` 与 `alerts`**：补 PromQL 模板和告警名→默认指标/日志关键词映射。缺项时 `metric_query` 返回 `mapping_error`，`live` 不回退 fixture。
3. **`data/runbooks/<service>.yaml`**：写 `procedures[].pattern` 与 `steps`；匹配不到时如实标注 `No runbook consulted.`，不编造处置步骤。
4. **`docker/prometheus_rules.yml`**（仅当告警由本项目 Prometheus 产生）：新增规则，`labels` 必须带 `service`、`environment`、`cluster`、`metric`；外部 Alertmanager 推来的告警跳过此步。
5. **生效与验证**：`docker compose --profile node-exporter up -d --build app prometheus`，再查 Prometheus 是否有对应样本、发起一次告警，核对 `alert_events` 与报告的 `findings.evidence` / `data_gaps` / `tool_errors`。

> 说明：`host_metrics` 是给 `host_check` 用的固定主机检查项白名单，与告警类型无关；`network_diag`、`log_search` 不依赖服务映射（日志仍受服务/环境过滤）。

---

## 10. 最终验收打勾清单

- [x] `docker compose --profile node-exporter ps` 全部 healthy，`elk-seed` Exited (0)
- [x] `/health`、`/ready` 返回正常，`/metrics` 有应用指标
- [x] Prometheus targets 中 `app`、`demo-exporter`、`node-exporter` 全 UP
- [ ] Web 注册登录成功，`host_disk_full` 调查的 plan / SSE step / `findings.evidence` 均出现 `host_check`、`network_diag`
- [ ] `host_check` live 返回 `[success] prometheus:default`（非 `NO_DATA`）
- [ ] `node_listening_port` 与 `node_process_info` 指标有真实宿主机数据，`host_check[{"check":"listening_ports"}]` 与 `{"check":"processes"}` 返回端口清单和 Top 进程
- [ ] 安全分支：原始 PromQL、外部目标、非法端口均被拒绝
- [ ] （可选）netlab 4 个 `check.sh` 全 PASS
- [ ] （可选）Ansible `--check` 与 `--apply --confirm` 审计日志两条 `status: ok`
