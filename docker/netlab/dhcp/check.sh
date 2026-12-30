#!/usr/bin/env bash
set -euo pipefail

CONTAINER="${1:-sre-netlab-netlab-dhcp-1}"

if ! command -v docker >/dev/null 2>&1; then
  echo "FAIL: docker is not installed"
  exit 1
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "FAIL: container $CONTAINER not running (start with: docker compose -f docker/netlab/compose.yml --profile netlab up -d)"
  exit 1
fi

echo "[dhcp] checking dnsmasq config syntax inside $CONTAINER..."
docker exec "$CONTAINER" sh -c '
  command -v dnsmasq >/dev/null 2>&1 &&
  dnsmasq --test --conf-file=/dev/null --dhcp-range=172.28.10.100,172.28.10.150,12h >/dev/null 2>&1
' && echo "PASS: DHCP dnsmasq configuration is valid" || {
  echo "FAIL: DHCP dnsmasq check failed"
  exit 1
}
