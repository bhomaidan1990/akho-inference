#!/bin/sh
# Static deployment hardening checks. No service is started, no secret read.
set -eu
fail=0
check() {
  if grep -q "$1" docker-compose.yml; then echo "PASS $2"; else echo "FAIL $2"; fail=1; fi
}
check '127.0.0.1' "management bind defaults to loopback"
check 'sha256:eea4d16c' "LlamaRack image pinned by digest"
check 'allow-command-registration=false' "swarm command registration disabled"
check 'allow-agent-tasks=false' "autonomous agent tasks disabled"
if grep -q allow-agent-tasks Dockerfile.local-swarm-mcp && test -f patches/local-swarm-mcp-allow-agent-tasks.patch; then echo "PASS allow-agent-tasks patch applied in image build"; else echo "FAIL allow-agent-tasks patch missing"; fail=1; fi
check 'HOME: /tmp' "swarm HOME set for lock file"
check 'tmpfs:' "swarm tmpfs for restart lock"
check 'max-concurrent-per-backend' "swarm concurrency cap configured"
check 'no-new-privileges' "no-new-privileges set"
if grep -q 'spawn_agent_task\|mcp_servers' docker-compose.yml config/local-swarm/config.example.yaml; then
  echo "FAIL downstream agent access present"; fail=1
else
  echo "PASS no downstream MCP or spawn_agent_task config"
fi
if grep -Eq '^[[:space:]]*-[[:space:]]*"?[0-9]+:' docker-compose.yml; then
  echo "FAIL public port mapping found"; fail=1
else
  echo "PASS no public port mapping"
fi
if grep -RqiE '(api[_-]?key|token)[[:space:]]*[:=][[:space:]]*[A-Za-z0-9_-]{16,}' .env.example config/; then
  echo "FAIL possible secret in example config"; fail=1
else
  echo "PASS no secret values in example config"
fi
exit "$fail"
