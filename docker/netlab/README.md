# Docker 网络实验（`netlab` profile）

本目录提供 4 个独立的网络实验，默认**不随**主 `docker-compose.yml` 启动，避免拖慢主栈。
所有实验容器仅授予最小能力（`NET_ADMIN` / `NET_RAW`），**不使用** `privileged: true`。

> 定位说明：默认 `app` 容器是非 root `python:3.12-slim`，不含 `ping` / `traceroute` / `tcpdump`。
> ICMP ping、抓包过滤、路由协议与防火墙实验统一在此 `netlab` 环境中进行。

## 启动与自校验

```bash
docker compose -f docker/netlab/compose.yml --profile netlab up -d

bash docker/netlab/tcpdump/check.sh
bash docker/netlab/dhcp/check.sh
bash docker/netlab/ospf/check.sh
bash docker/netlab/iptables/check.sh
```

停止并清理：

```bash
docker compose -f docker/netlab/compose.yml --profile netlab down
```

## 实验清单

| 实验 | 容器 | 核心知识点 |
|---|---|---|
| `tcpdump` | `netlab-tcpdump` | 抓包过滤、ICMP 连通性验证、pcap 文件 |
| `dhcp` | `netlab-dhcp` | dnsmasq 地址池与租约配置校验 |
| `ospf` | `netlab-router` | FRR 路由表、IPv4 转发、静态/RIP/OSPF |
| `iptables` | `netlab-fw` | 默认 DROP、LOG 审计前缀、DNAT 端口转发 |

参考思路：`zAzot/network-labs-in-docker`（按本项目最小权限与中文文档风格重写）。
