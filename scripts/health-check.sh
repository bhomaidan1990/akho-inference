#!/bin/sh
# Health check from the host. Management port is loopback only by default.
set -eu
bind="${LLAMARACK_MANAGEMENT_BIND:-127.0.0.1}"
port="${LLAMARACK_MANAGEMENT_PORT:-8888}"
curl -fsS "http://${bind}:${port}/health"
echo
echo "PASS llamarack health"
