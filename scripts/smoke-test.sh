#!/bin/sh
# LlamaRack smoke test. Requires a running stack, an inference API key in
# LLAMARACK_INFERENCE_API_KEY, and one Instance slug in
# LLAMARACK_INSTANCE_SLUG after live discovery. Prints no secrets.
set -eu
bind="${LLAMARACK_MANAGEMENT_BIND:-127.0.0.1}"
port="${LLAMARACK_MANAGEMENT_PORT:-8888}"
base="http://${bind}:${port}"
: "${LLAMARACK_INFERENCE_API_KEY:?set LLAMARACK_INFERENCE_API_KEY in local .env}"
: "${LLAMARACK_INSTANCE_SLUG:?set LLAMARACK_INSTANCE_SLUG after live discovery}"
auth="Authorization: Bearer ${LLAMARACK_INFERENCE_API_KEY}"
echo "health:"
curl -fsS "${base}/health"; echo
echo "models:"
curl -fsS -H "$auth" "${base}/v1/models"; echo
echo "chat completion, model=${LLAMARACK_INSTANCE_SLUG}:"
curl -fsS -H "$auth" -H "Content-Type: application/json" \
  "${base}/v1/chat/completions" \
  -d "{\"model\":\"${LLAMARACK_INSTANCE_SLUG}\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: ready\"}],\"max_tokens\":16,\"temperature\":0}"
echo
echo "PASS llamarack smoke"
echo "NOT RUN streaming, cancellation, unload, reload, eviction: qualify manually per docs/operations.md"
