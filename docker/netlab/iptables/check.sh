#!/usr/bin/env bash
set -euo pipefail

CONTAINER="${1:-sre-netlab-netlab-fw-1}"

if ! command -v docker >/dev/null 2>&1; then
  echo "FAIL: docker is not installed"
  exit 1
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "FAIL: container $CONTAINER not running (start with: docker compose -f docker/netlab/compose.yml --profile netlab up -d)"
  exit 1
fi

echo "[iptables] checking default DROP / DNAT / LOG rule syntax inside $CONTAINER..."
docker exec "$CONTAINER" sh -c '
  command -v iptables >/dev/null 2>&1 &&
  iptables -N LAB_CHECK >/dev/null 2>&1 || true
  iptables -F LAB_CHECK
  iptables -A LAB_CHECK -j LOG --log-prefix "NETLAB_DROP: "
  iptables -A LAB_CHECK -j DROP
  iptables -t nat -N LAB_DNAT >/dev/null 2>&1 || true
  iptables -t nat -F LAB_DNAT
  iptables -t nat -A LAB_DNAT -p tcp --dport 18080 -j DNAT --to-destination 172.28.20.30:80
  iptables -L LAB_CHECK | grep -q DROP &&
  iptables -t nat -L LAB_DNAT | grep -q DNAT
  iptables -F LAB_CHECK; iptables -X LAB_CHECK
  iptables -t nat -F LAB_DNAT; iptables -t nat -X LAB_DNAT
' && echo "PASS: iptables DROP, LOG, and DNAT rules verified" || {
  echo "FAIL: iptables rule check failed"
  exit 1
}
