#!/usr/bin/env bash
set -euo pipefail

CONTAINER="${1:-sre-netlab-netlab-tcpdump-1}"

if ! command -v docker >/dev/null 2>&1; then
  echo "FAIL: docker is not installed"
  exit 1
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "FAIL: container $CONTAINER not running (start with: docker compose -f docker/netlab/compose.yml --profile netlab up -d)"
  exit 1
fi

echo "[tcpdump] checking ICMP capture filter inside $CONTAINER..."
docker exec "$CONTAINER" sh -c '
  timeout 4 tcpdump -i eth0 -c 1 icmp -w /tmp/lab_icmp.pcap >/tmp/tcpdump.log 2>&1 &
  PID=$!
  sleep 0.5
  ping -c 1 172.28.10.1 >/dev/null 2>&1 || true
  wait "$PID" || true
  test -s /tmp/lab_icmp.pcap
' && echo "PASS: tcpdump captured ICMP traffic" || {
  echo "FAIL: tcpdump did not capture ICMP traffic"
  exit 1
}
