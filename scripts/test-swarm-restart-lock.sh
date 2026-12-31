#!/bin/sh
# Prove local-swarm-mcp startup is not blocked by a stale daemon lock.
# The lock path is deliberately on a persistent volume, the worst case:
# an unclean kill leaves {"pid":1} behind, the same container restarts
# as PID 1 again, and startup must reclaim the lock. Recreate with the
# same volume must also start and keep persistent state. No real backend
# or secret is used; the backend URL points at a closed loopback port.
set -eu
cd "$(dirname "$0")/.."
image="${LOCAL_SWARM_IMAGE:-akho-inference/local-swarm-mcp:restart-lock-test}"
name="akho-swarm-restart-lock-test-$$-$(date +%s)"
volume="${name}-data"
port="${LOCAL_SWARM_TEST_PORT:-18093}"
key="restart-lock-test-key"
if [ "${SKIP_BUILD:-0}" != "1" ]; then
  docker build -f Dockerfile.local-swarm-mcp -t "$image" .
fi
cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker volume rm "$volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

run_swarm() {
  docker run -d --name "$name" -v "$volume:/data" -e HOME=/data/home \
    --tmpfs /tmp --security-opt no-new-privileges:true --cap-drop ALL \
    -p "127.0.0.1:${port}:8090" "$image" \
    -transport http -http-addr 0.0.0.0:8090 -api-key "$key" \
    -allow-command-registration=false -allow-agent-tasks=false \
    -max-concurrent-per-backend 1 -store-path /data/scratch.db \
    -host-store-path /data/hosts.db -mcp-server-store-path /data/mcp-servers.db \
    -log-path /data/daemon.log -lock-path /data/daemon.lock \
    -backend-name llamarack-local -backend-url http://127.0.0.1:9/v1 \
    -backend-model restart-lock-test -backend-key unused >/dev/null
}

wait_health() {
  i=0
  until curl -fsS -o /dev/null -H "Authorization: Bearer $key" \
      "http://127.0.0.1:${port}/admin/health"; do
    i=$((i + 1))
    if [ "$i" -gt 30 ]; then
      echo "FAIL swarm did not become healthy: $1"
      docker logs "$name" >&2 || true
      exit 1
    fi
    sleep 1
  done
  echo "PASS health: $1"
}

check_tools() {
  url="http://127.0.0.1:${port}/mcp"
  headers="$(mktemp)"
  curl -fsS -D "$headers" -o /dev/null -H "Authorization: Bearer $key" \
    -H "Accept: application/json, text/event-stream" \
    -H "Content-Type: application/json" "$url" \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"restart-lock-test","version":"1"}}}'
  session="$(grep -i '^Mcp-Session-Id:' "$headers" | tr -d '\r' | cut -d' ' -f2)"
  rm -f "$headers"
  if [ -z "$session" ]; then echo "FAIL no MCP session id: $1"; exit 1; fi
  curl -fsS -o /dev/null -H "Authorization: Bearer $key" \
    -H "Accept: application/json, text/event-stream" \
    -H "Content-Type: application/json" -H "Mcp-Session-Id: $session" "$url" \
    -d '{"jsonrpc":"2.0","method":"notifications/initialized"}' || true
  tools_json="$(curl -fsS -H "Authorization: Bearer $key" \
    -H "Accept: application/json, text/event-stream" \
    -H "Content-Type: application/json" -H "Mcp-Session-Id: $session" "$url" \
    -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}')"
  printf '%s' "$tools_json" | python3 -c '
import json, sys
raw = sys.stdin.read()
payload = None
for line in raw.splitlines():
    line = line.strip()
    if line.startswith("data:"):
        line = line[5:].strip()
    if line.startswith("{"):
        payload = json.loads(line)
if payload is None:
    payload = json.loads(raw)
names = sorted(t["name"] for t in payload["result"]["tools"])
for forbidden in ("spawn_agent_task", "list_available_agent_tools"):
    if forbidden in names:
        print("FAIL forbidden tool exposed:", forbidden); sys.exit(1)
for required in ("delegate_task", "spawn_task", "cancel_task"):
    if required not in names:
        print("FAIL required bounded tool missing:", required); sys.exit(1)
print("PASS tools/list bounded delegation, no autonomous agent tools")
'
  echo "PASS MCP tools: $1"
}

run_swarm
wait_health "initial start"
check_tools "initial start"
docker exec "$name" sh -c 'echo persistent-marker > /data/marker'
echo "lock before kill: $(docker exec "$name" cat /data/daemon.lock)"

docker kill --signal KILL "$name" >/dev/null
docker start "$name" >/dev/null
wait_health "same-container restart after unclean kill, stale PID 1 lock"
check_tools "same-container restart"
echo "lock after restart: $(docker exec "$name" cat /data/daemon.lock)"

docker rm -f "$name" >/dev/null
run_swarm
wait_health "recreate with persistent volume"
check_tools "recreate"
marker="$(docker exec "$name" cat /data/marker)"
if [ "$marker" != "persistent-marker" ]; then
  echo "FAIL persistent marker lost on recreate: $marker"
  exit 1
fi
echo "PASS persistent state survives recreate"
echo "PASS swarm restart lock lifecycle"
