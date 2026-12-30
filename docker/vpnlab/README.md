# WireGuard VPN 演示环境（`vpnlab` profile）

> **边界说明**：本目录仅用于本地学习与面试演示，**默认不启动**，CI 也不运行。启动 `wg-easy` 需要 `NET_ADMIN`、`SYS_MODULE` 与宿主机内核 WireGuard 支持。

## 启动方式

```bash
export WG_HOST=127.0.0.1
# 使用 wg-easy 官方推荐的方式生成 bcrypt PASSWORD_HASH，不要使用明文密码
docker compose -f docker/vpnlab/compose.yml --profile vpnlab up -d
```

Web 管理界面默认监听 `http://127.0.0.1:51821`，WireGuard UDP 端口为 `51820/udp`。

## 核心原理对照（结合 [wg0.conf.example](wg0.conf.example)）

1. **公私钥（Curve25519）**：每端各自保存 `PrivateKey`，只交换 `PublicKey`。`wg0` 接口通过公钥识别对端身份，无需传统证书链。
2. **Peer**：每个 `[Peer]` 代表一个远端节点（如办公笔记本或分部网关），配置其 `PublicKey`、`AllowedIPs` 以及可选的 `Endpoint`。
3. **`AllowedIPs`**：同时是**路由表**和**源地址访问控制（ACL）**：
   - 发包时：目的 IP 匹配哪个 Peer 的 `AllowedIPs`，就加密发给哪个 Peer。
   - 收包时：解密后源 IP 必须落在该 Peer 的 `AllowedIPs` 内，否则直接丢弃。
4. **IPv4 转发（`net.ipv4.ip_forward=1`）**：服务端默认只处理发往本机的包；开启转发后，才能把 `10.8.0.0/24` 发往内网 `172.28.0.0/16` 的数据包路由到 `eth0`。
5. **NAT（`MASQUERADE`）**：如果内网主机不知道回包给 `10.8.0.0/24` 的路由，就在服务端出口对 `wg0 → eth0` 做源地址伪装（SNAT/MASQUERADE），让回包先回到 VPN 服务端再解封装转给客户端。
