# VMware vSphere 只读适配与术语对照（`vsphere.py`）

> **边界说明**：仓库中的 [src/datasources/vsphere.py](../src/datasources/vsphere.py) 仅为 **只读 API 适配与 mock 单测演示**，默认通过 `ENABLE_VSPHERE_TOOL=false` 关闭，不包含任何关机、删除、修改配置、快照或迁移等写操作。

## vSphere 核心概念与 Proxmox VE 对照

| 概念 | VMware vSphere 含义 | Proxmox VE 对应概念 | 常见运维关注点 |
|---|---|---|---|
| **vCenter** | 集中管理多台 ESXi 主机的管理平面 | PVE Cluster（Web UI / API） | 集群级权限、HA/DRS、模板与监控汇总 |
| **ESXi** | 裸金属 Type-1 Hypervisor 宿主机 | PVE Node（基于 Debian + KVM） | 物理网卡、CPU/内存健康、管理网络 |
| **vSwitch** | 虚拟交换机（Standard / Distributed） | Linux Bridge (`vmbr0`) / Open vSwitch | VLAN 隔离、上行链路冗余、端口组策略 |
| **Datastore** | 共享/本地存储抽象（VMFS / NFS / vSAN） | Storage（LVM-Thin / ZFS / Ceph / NFS） | 容量水位、IOPS/延迟、存储可达性 |
| **HA** | High Availability，宿主机宕机后在健康节点重启 VM | PVE HA Manager | 仲裁、重启优先级、容量预留 |
| **DRS** | Distributed Resource Scheduler，按负载自动均衡 VM | PVE 无原生全自动 DRS（需社区工具或手动迁移） | CPU/内存热点、反亲和规则 |
| **vMotion** | 在不停机情况下跨 ESXi 在线迁移 VM 内存状态 | Live Migration (`qm migrate --online`) | 迁移专网带宽、共享存储与 CPU 兼容性 |
| **OVF / OVA** | 开放虚拟化格式（描述文件 + 磁盘镜像打包） | 导入为 QCOW2/RAW 模板（`qm importovf`） | 跨平台镜像分发与版本化模板 |

## 常用只读排查思路（不涉及写操作）

1. 通过 `ReadOnlyVSphereClient.get_cluster_summary()` 核对宿主机数量、在线 VM 数量和 Datastore 数量。
2. 通过 `list_datastores()` 检查 `accessible` 与剩余容量水位。
3. 通过 `list_hosts()` 检查 `connection_state` 是否出现 `notResponding` 或 `disconnected`。
4. 如需在真实环境运行，请单独安装 `pyvmomi` 并设置 `VSPHERE_HOST`、`VSPHERE_USER`、`VSPHERE_PASSWORD`；默认保持 `VSPHERE_VERIFY_TLS=true`。
