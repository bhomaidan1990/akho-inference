#!/bin/sh
# Build and run local-swarm-mcp isolated, assert actual MCP tools/list
# exposure. Autonomous agent tools must stay absent. No real backend or
# secret is used; the backend URL points at a closed loopback port.
set -eu
cd "$(dirname "$0")/.."
image="${LOCAL_SWARM_IMAGE:-akho-inference/local-swarm-mcp:tool-exposure-test}"
name="akho-swarm-tool-exposure-test-$$-$(date +%s)"
port="${LOCAL_SWARM_TEST_PORT:-18091}"
key="tool-exposure-test-key"
if [ "${SKIP_BUILD:-0}" != "1" ]; then
  docker build -f Dockerfile.local-swarm-mcp -t "$image" .
fi
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
docker run -d --name "$name" -e HOME=/data/home --tmpfs /tmp --security-opt no-new-privileges:true \
  --cap-drop ALL -p "127.0.0.1:${port}:8090" "$image" \
  -transport http -http-addr 0.0.0.0:8090 -api-key "$key" \
  -allow-command-registration=false -allow-agent-tasks=false \
  -max-concurrent-per-backend 1 -store-path /data/scratch.db \
  -host-store-path /data/hosts.db -mcp-server-store-path /data/mcp-servers.db \
  -log-path /data/daemon.log -lock-path /tmp/daemon.lock \
  -backend-name llamarack-local -backend-url http://127.0.0.1:9/v1 \
  -backend-model tool-exposure-test -backend-key unused >/dev/null
sleep 2
docker restart "$name" >/dev/null
echo restarted swarm container, lock file must not block startup
url="http://127.0.0.1:${port}/mcp"
headers="$(mktemp)"
trap 'rm -f "$headers"; cleanup' EXIT INT TERM
i=0
until curl -fsS -D "$headers" -o /dev/null -H "Authorization: Bearer $key" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" "$url" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"tool-exposure-test","version":"1"}}}'; do
  i=$((i + 1))
  if [ "$i" -gt 30 ]; then echo "FAIL swarm did not become ready"; docker logs "$name" >&2 || true; exit 1; fi
  sleep 1
done
session="$(grep -i '^Mcp-Session-Id:' "$headers" | tr -d '\r' | cut -d' ' -f2)"
if [ -z "$session" ]; then echo "FAIL no MCP session id"; exit 1; fi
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
print("tools:", ",".join(names))
for forbidden in ("spawn_agent_task", "list_available_agent_tools"):
    if forbidden in names:
        print("FAIL forbidden tool exposed:", forbidden); sys.exit(1)
for required in ("delegate_task", "spawn_task", "cancel_task"):
    if required not in names:
        print("FAIL required bounded tool missing:", required); sys.exit(1)
print("PASS actual MCP tools/list has bounded delegation, no autonomous agent tools")
'
