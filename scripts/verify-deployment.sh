#!/bin/sh
# Validate effective deployment config. Rendered Compose output is parsed
# internally and never printed because it can contain local secrets.
set -eu
cd "$(dirname "$0")/.."
compose_file="${COMPOSE_FILE:-docker-compose.yml}"
fail=0
check() {
  if grep -q "$1" "$compose_file"; then echo "PASS $2"; else echo "FAIL $2"; fail=1; fi
}
check 'sha256:eea4d16c' "LlamaRack image pinned by digest"
check 'allow-command-registration=false' "swarm command registration disabled"
check 'allow-agent-tasks=false' "autonomous agent tasks disabled"
if grep -q allow-agent-tasks Dockerfile.local-swarm-mcp && test -f patches/local-swarm-mcp-allow-agent-tasks.patch; then echo "PASS allow-agent-tasks patch applied in image build"; else echo "FAIL allow-agent-tasks patch missing"; fail=1; fi
check 'HOME: /data/home' "swarm home state is persistent"
check '/tmp/daemon.lock' "swarm daemon lock is runtime-only"
if grep -q daemon-lock-flock Dockerfile.local-swarm-mcp && test -f patches/local-swarm-mcp-daemon-lock-flock.patch; then echo "PASS daemon lock flock patch applied in image build"; else echo "FAIL daemon lock flock patch missing"; fail=1; fi
if grep -Fq "//go:build linux || darwin || dragonfly || freebsd || illumos || netbsd || openbsd" patches/local-swarm-mcp-daemon-lock-flock.patch && grep -Fq "//go:build windows || !(linux || darwin || dragonfly || freebsd || illumos || netbsd || openbsd)" patches/local-swarm-mcp-daemon-lock-flock.patch && ! grep -Fq "+//go:build !windows" patches/local-swarm-mcp-daemon-lock-flock.patch; then echo "PASS daemon lock flock build constraint is platform-scoped"; else echo "FAIL daemon lock flock build constraint is too broad"; fail=1; fi
check 'max-concurrent-per-backend' "swarm concurrency cap configured"
if grep -q 'spawn_agent_task\|mcp_servers' "$compose_file" config/local-swarm/config.example.yaml; then
  echo "FAIL downstream agent access present"; fail=1
else
  echo "PASS no downstream MCP or spawn_agent_task config"
fi
if grep -RqiE '(api[_-]?key|token)[[:space:]]*[:=][[:space:]]*[A-Za-z0-9_-]{16,}' .env.example config/; then
  echo "FAIL possible secret in example config"; fail=1
else
  echo "PASS no secret values in example config"
fi

if [ -n "${LLAMARACK_INSTANCE_SLUG:-}" ] && printf '%s' "$LLAMARACK_INSTANCE_SLUG" | grep -qiE '^(fleet|worker|instance|model|placeholder|verify|test|default|local)[-_]?([a-z]|[0-9]+)?$'; then
  echo "FAIL LLAMARACK_INSTANCE_SLUG is a placeholder alias, derive it from live model metadata with scripts/model_identity.py"
  fail=1
else
  echo "PASS LLAMARACK_INSTANCE_SLUG is not a placeholder alias"
fi
# Required values only need a rendering value. Existing environment
# values, including bind overrides, are preserved and therefore validated.
LLAMARACK_INSTANCE_SLUG="${LLAMARACK_INSTANCE_SLUG:-example-model-ctx4096-p1-cuda0-r1}"
LLAMARACK_INFERENCE_API_KEY="${LLAMARACK_INFERENCE_API_KEY:-verify-deployment}"
LOCAL_SWARM_API_KEY="${LOCAL_SWARM_API_KEY:-verify-deployment}"
export LLAMARACK_INSTANCE_SLUG LLAMARACK_INFERENCE_API_KEY LOCAL_SWARM_API_KEY
rendered="$(mktemp)"
trap 'rm -f "$rendered"' EXIT INT TERM
if ! docker compose -f "$compose_file" config --format json >"$rendered" 2>/dev/null; then
  echo "FAIL effective Compose config does not render"
  exit 1
fi
if ! python3 - "$rendered" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    services = json.load(f).get("services", {})
loopback = {"127.0.0.1", "::1", "localhost"}
errors = []
for name, service in services.items():
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            host = str(port.get("host_ip") or "")
            published = port.get("published")
            target = port.get("target")
        else:
            host, published, target = "", None, port
        if host not in loopback:
            errors.append(f"{name} publishes {published}->{target} on non-loopback host {host or '<all interfaces>'}")
    if "ALL" not in (service.get("cap_drop") or []):
        errors.append(f"{name} does not drop ALL capabilities")
    if "no-new-privileges:true" not in (service.get("security_opt") or []):
        errors.append(f"{name} does not set no-new-privileges")
if "ollama" in services:
    errors.append("ollama service present, Ollama is deprecated legacy explicit only")
for name, service in services.items():
    if "ollama" in json.dumps(service).lower():
        errors.append(f"{name} references Ollama, Ollama is deprecated legacy explicit only and must not be deployed or forwarded here")
for name, service in services.items():
    for port in service.get("ports") or []:
        published = port.get("published") if isinstance(port, dict) else None
        target = port.get("target") if isinstance(port, dict) else port
        if str(published) == "11434" or str(target) == "11434":
            errors.append(f"{name} publishes legacy Ollama port 11434")
with open(sys.argv[1], encoding="utf-8") as f:
    networks = json.load(f).get("networks", {})
if (networks.get("akho-inference") or {}).get("name") != "akho-inference":
    errors.append("akho-inference network must keep its fixed name for pre-created reuse")
swarm = services.get("local-swarm-mcp", {})
if swarm.get("ports"):
    errors.append("local-swarm-mcp must not publish a host port")
if not swarm.get("healthcheck", {}).get("test"):
    errors.append("local-swarm-mcp healthcheck missing")
command = [str(x) for x in swarm.get("command") or []]
for flag, value in {
    "-store-path": "/data/scratch.db",
    "-host-store-path": "/data/hosts.db",
    "-mcp-server-store-path": "/data/mcp-servers.db",
    "-log-path": "/data/daemon.log",
    "-lock-path": "/tmp/daemon.lock",
}.items():
    if flag not in command or command[command.index(flag) + 1] != value:
        errors.append(f"local-swarm-mcp {flag} must be {value}")
if (swarm.get("environment") or {}).get("HOME") != "/data/home":
    errors.append("local-swarm-mcp HOME must be /data/home")
if errors:
    for error in errors:
        print("FAIL", error)
    raise SystemExit(1)
print("PASS effective Compose has no Ollama service or legacy port, network name fixed")
print("PASS effective Compose ports are loopback-only and swarm publishes none")
print("PASS effective Compose hardening, healthcheck, and state paths")
PY
then
  fail=1
fi
exit "$fail"
