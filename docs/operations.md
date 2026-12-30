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
dashboard disabled, command registration disabled, agent tasks disabled
(-allow-agent-tasks=false, local patch on the pinned upstream commit so
spawn_agent_task and list_available_agent_tools are not offered), no
downstream MCP servers, one concurrent request per backend by default, and
persistent bbolt scratch at data/swarm/scratch.db. Backend flags point at
http://llamarack:8000/v1 with the exact Instance slug and inference key from
local .env. The bind-mounted data/swarm directory must be writable by the
non-root swarm user (uid 100, gid 101), for example
sudo chown 100:101 data/swarm, or scratch tools fail with permission denied.

Qualification checklist: backend health, synchronous delegate_task, async
spawn_task, task_status, wait_task, cancel_task, session multi-turn, scratch
write and read, scratch persistence after container restart, and confirmation
that task and session registries are in-memory and disappear on restart.

## Stage 3 results, 2026-12-30

Live qualification on Alienware GTX 1070 Max-Q, driver 580.196.11,
LlamaRack Instance lfm2-5-gtx, isolated private network, loopback test
ports only, no mock backend.

- Image build PASS: pinned upstream commit
  72d8ac9ed53abc8a9293183190078c58a2037112, 24.3 MB, non-root swarm user,
  MIT license copied, no secrets in image history.
- Stack and auth PASS: LlamaRack health 200, swarm MCP unauthenticated and
  wrong bearer token both 401, authenticated initialize PASS.
- Tools PASS after fix: upstream offered spawn_agent_task even with no
  downstream servers. Local patch
  patches/local-swarm-mcp-allow-agent-tasks.patch adds -allow-agent-tasks,
  default off, compose passes false. Retest tools/list has 25 tools with
  spawn_agent_task and list_available_agent_tools absent, downstream server
  list empty, no shell or filesystem tools.
- Synchronous delegation PASS: summarization cold 26.5 s including model
  load at 917 MiB VRAM, formatting, structured extraction and
  classification warm under 0.2 s, unknown backend error reported.
- Async PASS: spawn_task, task_status, wait_task and list_tasks completed
  with result, cancel_task cancelled a running task, one concurrent
  request per backend configured.
- Sessions and context PASS: multi-turn session recalled the code word,
  history and list correct, close PASS, compact_context and
  estimate_tokens PASS.
- Scratch PASS: set, get and list, value persisted across swarm container
  recreate, delete PASS. Task and session registries are in-memory and
  empty after restart, as documented.
- Security PASS: production compose publishes no swarm port, qualification
  ports loopback only, swarm environment holds only the inference and swarm
  keys, no LlamaRack management credential, dashboard and command
  registration disabled.
- Cleanup PASS: qualification containers and network removed, GPU back to
  7 MiB, Akho gateway 200, Ollama idle.
