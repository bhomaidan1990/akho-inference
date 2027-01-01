#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export LLAMARACK_INSTANCE_SLUG=example-model-ctx4096-p1-cuda0-r1
if LLAMARACK_INSTANCE_SLUG=fleet-a ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL placeholder Instance slug accepted"; exit 1
fi
echo "PASS placeholder Instance slug rejected"
export LLAMARACK_INFERENCE_API_KEY=verify-test
export LOCAL_SWARM_API_KEY=verify-test
LLAMARACK_MANAGEMENT_BIND=127.0.0.1 ./scripts/verify-deployment.sh >/dev/null
echo "PASS loopback environment override accepted"
if LLAMARACK_MANAGEMENT_BIND=0.0.0.0 ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL public environment override accepted"; exit 1
fi
echo "PASS public environment override rejected"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT INT TERM
cp docker-compose.yml "$tmp/compose.yml"
python3 - "$tmp/compose.yml" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
s = s.replace('      - "${LLAMARACK_MANAGEMENT_BIND:-127.0.0.1}:${LLAMARACK_MANAGEMENT_PORT:-8888}:8000"',
'''      - target: 8000
        published: "8888"
        host_ip: 0.0.0.0
        protocol: tcp''')
open(p, "w").write(s)
PY
if COMPOSE_FILE="$tmp/compose.yml" ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL public long-syntax port accepted"; exit 1
fi
echo "PASS public long-syntax port rejected"
python3 - "$tmp/compose.yml" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read().replace("host_ip: 0.0.0.0", "host_ip: 127.0.0.1")
s = s.replace("    depends_on:\n      - llamarack", "    ports:\n      - \"127.0.0.1:18090:8090\"\n    depends_on:\n      - llamarack")
open(p, "w").write(s)
PY
if COMPOSE_FILE="$tmp/compose.yml" ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL published swarm port accepted"; exit 1
fi
echo "PASS published swarm port rejected"
cp docker-compose.yml "$tmp/compose.yml"
python3 - "$tmp/compose.yml" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
s = s.replace("networks:\n  akho-inference:", "  ollama:\n    image: ollama/ollama\n    ports:\n      - \"127.0.0.1:11434:11434\"\nnetworks:\n  akho-inference:", 1)
open(p, "w").write(s)
PY
if COMPOSE_FILE="$tmp/compose.yml" ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL legacy Ollama service accepted"; exit 1
fi
echo "PASS legacy Ollama service rejected"

cp docker-compose.yml "$tmp/compose.yml"
python3 - "$tmp/compose.yml" <<'PYEOF'
import sys
p = sys.argv[1]
s = open(p).read()
s = s.replace("networks:\n  akho-inference:", "  legacy-forwarder:\n    image: ollama/ollama\nnetworks:\n  akho-inference:", 1)
open(p, "w").write(s)
PYEOF
if COMPOSE_FILE="$tmp/compose.yml" ./scripts/verify-deployment.sh >/dev/null 2>&1; then
  echo "FAIL renamed legacy Ollama service accepted"; exit 1
fi
echo "PASS renamed legacy Ollama service rejected"
