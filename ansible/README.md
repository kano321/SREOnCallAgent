# Ansible 自动化演示（`ansible/`）

本目录提供与 `SREOnCallAgent` 配套的最小可验证 Ansible 自动化剧本，覆盖：
1. `demo_exporter` role：部署并校验 `docker/demo_exporter.py` 语法及 `/healthz`。
2. `nginx_proxy` role：渲染 Nginx 反向代理配置（`nginx.conf.j2`）并执行 `nginx -t` 校验。

## 安全调用方式（推荐）

请通过受控封装脚本 [run_playbook.py](../scripts/run_playbook.py) 执行：

```bash
# 默认以 --check 模式（dry-run）运行
python scripts/run_playbook.py site

# 仅在显式确认后才允许实际变更
python scripts/run_playbook.py site --apply --confirm
```

封装脚本强制执行以下约束：
- 仅允许白名单内的 playbook 名称（当前为 `site`），拒绝任意路径或额外 Ansible 参数。
- 默认附加 `--check`，每次执行均向 `output/ansible_audit.log` 追加 JSONL 审计日志。
- 不允许从 LLM 输出直接拼接命令或参数。

## 本地容器验证（无需宿主机安装 Ansible）

可参考 `Yoas1/ansible-handson` 的三容器结构，或直接用一次性容器执行：

```bash
docker run --rm -v "$(pwd)":/workspace -w /workspace/ansible \
  cytopia/ansible:latest-tools \
  ansible-playbook -i inventory.ini playbooks/site.yml --check
```

若目标环境未安装 Nginx 或 `demo-exporter` 未在同容器内启动，对应校验任务会以 `failed_when: false` 打印状态，不会伪造通过结果。
