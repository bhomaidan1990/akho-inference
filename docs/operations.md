# Operations

## Start LlamaRack

```sh
cp .env.example .env
mkdir -p data/config data/models data/swarm
docker compose up -d llamarack
./scripts/health-check.sh
```

Management UI is at http://127.0.0.1:8888 on the host only. Create the
initial management account there, then create a separate inference API key.
Never give management credentials to an agent.

## Register a model and one Instance

1. Place one compatible GGUF artifact in data/models, or download one through
   LlamaRack Discover. Do not copy Ollama internal blobs and assume they work.
2. Register the Model in LlamaRack and check GGUF metadata, tokenizer and
   chat template.
3. Create exactly one initial Instance. Conservative profile for 8 GB VRAM:
   one active Instance, shared by compatible workers, context as small as the
   workload allows, on-demand autoload, idle unload enabled, evictable under
   resource pressure, active requests protected.
4. Record slug, artifact, quantization, context and GPU allocation in the
   Stage 2 issue. Put the slug in local .env as LLAMARACK_INSTANCE_SLUG and
   the inference key as LLAMARACK_INFERENCE_API_KEY. Neither is committed.
5. Run ./scripts/smoke-test.sh. Then qualify streaming, cancellation, cold
   load, warm inference, unload, reload, eviction and shared Instance use,
   recording PASS, FAIL or NOT RUN for each in the issue.

## Stage 2 results, 2026-12-30

- Deployment files PASS static validation: docker compose config renders the
  pinned official image, private network, loopback management bind, GPU
  reservation, persistent config and models volumes, healthcheck and restart
  policy.
- Live LlamaRack start: NOT RUN in this run. ai-pc VRAM was 16595 MiB of
  20475 MiB used by an existing Ollama process that must not be disturbed,
  no local GGUF artifact was found in the searched workspace paths, and
  upstream runtime execution still needs the Stage 1 GTX gate on Alienware.
- Model registration, Instance creation, inference, streaming, cancellation
  and lifecycle: NOT RUN, no slug or artifact is claimed.
- Issue stays open until one real Instance passes the smoke test and
  lifecycle qualification on the target hardware.

## Stop and backup

```sh
docker compose down
```

Before upgrading LlamaRack, stop the manager and back up data/config
manager.db plus any -wal and -shm sidecars. Models in data/models are
artifacts, not state. Never delete data/ as cleanup without naming it.

## local-swarm-mcp

```sh
docker compose up -d local-swarm-mcp
```

The service has no published host port. It listens on 0.0.0.0:8090 inside the
private network only, requires the LOCAL_SWARM_API_KEY bearer token, has the
dashboard disabled, command registration disabled, no downstream MCP servers,
one concurrent request per backend by default, and persistent bbolt scratch
at data/swarm/scratch.db. Backend flags point at http://llamarack:8000/v1
with the exact Instance slug and inference key from local .env.

Qualification checklist: backend health, synchronous delegate_task, async
spawn_task, task_status, wait_task, cancel_task, session multi-turn, scratch
write and read, scratch persistence after container restart, and confirmation
that task and session registries are in-memory and disappear on restart.

## Stage 3 results, 2026-12-30

- Packaging PASS static validation: Dockerfile pins upstream commit
  72d8ac9ed53abc8a9293183190078c58a2037112 and builder and runtime digests,
  copies the MIT license, runs as a non-root user. Compose config renders
  with required secret variables and no published swarm port.
- Image build and live MCP proof: NOT RUN in this run, because Stage 2 live
  LlamaRack Instance proof is NOT RUN and upstream runtime execution is
  gated on that qualification. No mock result is presented as real proof.
- Issue stays open until synchronous and asynchronous delegation pass against
  the real LlamaRack backend.

## Stage 6 deployment hardening, 2026-12-30

- Static checks PASS through scripts/verify-deployment.sh: loopback
  management bind, pinned LlamaRack digest, command registration disabled,
  concurrency cap present, no-new-privileges, no downstream MCP or
  spawn_agent_task config, no public port mapping, no secret values in
  example config.
- Swarm container drops all Linux capabilities. Both services set
  no-new-privileges. Dashboard stays disabled because -ui is never passed.
- Live restart, scratch persistence and failure smoke: NOT RUN, dependent on
  Stage 2 and 3 live qualification. Issue stays open for that gate.
