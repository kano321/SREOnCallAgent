#!/usr/bin/env bash
set -euo pipefail

CONTAINER="${1:-sre-netlab-netlab-router-1}"

if ! command -v docker >/dev/null 2>&1; then
  echo "FAIL: docker is not installed"
  exit 1
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "FAIL: container $CONTAINER not running (start with: docker compose -f docker/netlab/compose.yml --profile netlab up -d)"
  exit 1
fi

echo "[ospf] checking IPv4 forwarding and FRR routing table inside $CONTAINER..."
docker exec "$CONTAINER" sh -c '
  test "$(cat /proc/sys/net/ipv4/ip_forward)" = "1" &&
  vtysh -c "show ip route" >/dev/null 2>&1
' && echo "PASS: FRR router forwarding and route table verified" || {
  echo "FAIL: FRR router check failed"
  exit 1
}
