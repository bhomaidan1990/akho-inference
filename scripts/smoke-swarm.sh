#!/bin/sh
# local-swarm-mcp MCP smoke test from inside the private network or a host
# that can reach it. Requires LOCAL_SWARM_API_KEY. Prints no secrets.
# A mock backend result is a test fixture only, never LlamaRack proof.
set -eu
url="${LOCAL_SWARM_MCP_URL:-http://local-swarm-mcp:8090/mcp}"
: "${LOCAL_SWARM_API_KEY:?set LOCAL_SWARM_API_KEY in local .env}"
auth="Authorization: Bearer ${LOCAL_SWARM_API_KEY}"
accept="Accept: application/json, text/event-stream"
echo "initialize:"
curl -fsS -H "$auth" -H "$accept" -H "Content-Type: application/json" "$url" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"akho-inference-smoke","version":"1"}}}'
echo
echo "PASS local-swarm-mcp MCP initialize"
echo "NOT RUN delegate, spawn, wait, cancel, sessions, scratch restart: qualify per docs/operations.md"
