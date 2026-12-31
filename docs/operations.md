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

## Live qualification on Alienware, 2026-12-30 evening

Isolated qualification project akho-inference-qual ran the pinned official
image on Alienware with a private network, loopback-only
127.0.0.1:18888 management port, persistent config and models volumes under
the evidence folder, and secrets in a mode 600 local env file. Akho, Penpot
and Ollama were not disturbed.

Auth PASS: health returned ok, unauthenticated management models returned
401, unauthenticated /v1/models returned 401 invalid_api_key, bootstrap and
login worked, a separate inference API key was created, authenticated
/v1/models returned the Instance slug after registration.

Artifact results:

- Ollama lfm2.5-thinking Q4_K_M blob, 731152832 bytes, GGUF magic and
  sha256 verified: FAIL in bundled llama.cpp b10853, tensor
  token_embd_norm.weight not found. Ollama storage is not assumed compatible,
  and this proves why.
- Ollama lfm3-vl Q4_K_M model blob plus mmproj projector: FAIL, unknown
  model architecture lfm3 in bundled llama.cpp b10853.
- Official LiquidAI LFM2.5-1.2B-Instruct-GGUF at revision
  8ed288026e23958ad9dfa92d53ed773a8eee7125, file
  LFM2.5-1.2B-Instruct-Q4_K_M.gguf, 730895168 bytes, sha256
  b1b3de114215d9507409a662a501a631095a479a419584e8a2ded6304b19b4f5 verified.
  Architecture lfm2, quantization Q4_K_M, trained context 128000, configured
  context 4096. License is the LFM Open License in the upstream repo, not
  MIT or Apache.

One Instance was registered: slug lfm2-5-gtx, model slug
lfm2-5-1-2b-instruct-q4-k-m, context 4096, manual GPU mode CUDA0,
n-gpu-layers 999, parallel 1, max pending requests 1, autoload enabled,
always-on disabled, eviction enabled, idle unload 300 seconds. The slug was
the exact /v1/models ID.

GPU inference FAIL: cold chat returned 503 worker exited during startup.
Worker log root cause: CUDA error: the provided PTX was compiled with an
unsupported toolchain. Image CUDA 12.8, Alienware driver 555.42.02, GTX 1070
Max-Q compute 6.1. VRAM stayed 3453 MiB used and 4655 MiB free, only the
existing Ollama llama-server held GPU memory. No GPU OOM occurred.

CPU diagnostic PASS, not GPU proof: with GPU visibility emptied only for
diagnosis, cold chat returned ready in 4.143 seconds, warm chat returned 4
in 0.581 seconds, streaming count worked, bad model returned 404
model_not_found, bad auth returned 401, client cancellation after 3 chunks
recovered with a sane alive reply, stop reached UNLOADED, autoload reload
returned reloaded in 2.343 seconds, shared second request returned shared
in 0.214 seconds. Instance config was restored to manual CUDA0 with
n-gpu-layers 999 and stopped after the diagnostic.

NOT RUN: GPU warm inference, GPU streaming, GPU cancellation, GPU lifecycle,
idle unload timing, resource-pressure eviction, active inference under
pressure, and context-limit error proof. Eviction under pressure was not run
because GPU inference is blocked by the driver and Ollama must not be
disturbed.

Stage 2 gate remains open. LlamaRack deployment, auth, model registration,
Instance registration and CPU lifecycle are proven. GPU serving is FAIL on
the current Alienware driver, so this PR stays draft with Refs, not Closes.
Next step is a Belal decision: update the Alienware NVIDIA driver for CUDA
12.8 PTX support, or qualify a different pinned LlamaRack image with an
older CUDA toolchain. Ollama fallback remains required.

## GPU rerun after driver 580 update, 2026-12-30 night

Ubuntu nvidia-driver-580 580.196.11 installed and Alienware rebooted after
other work completed. Driver 580.196.11 loaded, Akho, Penpot and Ollama
verified healthy after reboot. Isolated qualification project reran with the
same pinned official image, private network, loopback-only 127.0.0.1:18888,
existing LiquidAI model and Instance lfm2-5-gtx, manual CUDA0, n-gpu-layers
999, parallel 1, max pending 1, context 4096, autoload on, always-on off,
eviction on, idle unload 300 seconds.

- Auth and discovery PASS: unauthenticated /v1/models 401, authenticated
  /v1/models returned lfm2-5-gtx, Instance config verified via management API.
- Cold GPU chat PASS: ready in 24.299s including first PTX JIT, predicted
  130.7 tok/s. llama-server used 908 MiB VRAM, total 917 MiB used.
- Warm GPU chat PASS: 4 in 0.035s, prompt 955 tok/s, predicted 132 tok/s.
- Streaming PASS: 16 chunks, DONE received, predicted 140 tok/s.
- Errors PASS: bad model 404 model_not_found, bad auth 401 invalid_api_key.
- Cancellation PASS: client abort after 3 chunks, next chat Alive in 0.038s.
- Unload PASS: stop 204, runtime UNLOADED, VRAM back to 7 MiB used.
- Reload PASS: autoload chat reloaded in 1.263s, shared request shared in
  0.030s at 144 tok/s predicted, runtime READY.
- Context probe PASS: 3513 prompt tokens served within configured 4096
  context, prompt 1307ms.
- Idle unload PASS: loaded at 917 MiB, still READY at 300s, UNLOADED by
  330s, VRAM back to 7 MiB used.
- NOT RUN: resource-pressure eviction and active inference under pressure.
  No second model was loaded to force eviction and Ollama was not disturbed,
  so eviction under pressure remains unproven.
- Cleanup PASS: qualification container and network removed, Akho gateway
  200, Ollama responding, GPU baseline 7 MiB used, driver 580.196.11.

Stage 2 GPU serving and lifecycle are now proven on the target GTX 1070.
The PR stays draft with Refs until Belal decides whether the remaining
pressure eviction proof is required before closing, or merges in stack order.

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

## Resource-pressure eviction proof

Live proof FAIL on Alienware GTX 1070, driver 580.196.11, pinned
LlamaRack v1.0.3, on 2026-12-31. The harness is
`scripts/pressure_eviction.py`, with mock coverage in
`scripts/test_pressure_eviction.py`.

Strict rerun evidence `63-pressure-eviction.json`: four protected filler
Instances plus a low-priority, eviction-enabled victim used 4549 MiB VRAM.
Victim active streaming completed with `data: [DONE]` and was not evicted
while active. Pressure during active and retry after active both returned
503, need 895710080 more usable VRAM bytes, eligible eviction victims can
free only 0. No EVICTED state or new pressure cause appeared. Cleanup
restored victim and pressure exactly to UNLOADED.

Eligibility remained zero across low, normal and high victim priority,
always-on on and off, manual CUDA0 and auto GPU mode, distinct victim model
artifact, management start and inference autoload, and pid host process
visibility. Do not rely on resource-pressure eviction in this deployment.
Safe configuration is one active Instance, shared compatible workers,
conservative context, idle unload, and fail-closed admission when another
Instance cannot fit. Issue #3 stays open.

Prepare two distinct evictable Instances in an isolated LlamaRack project:
a lower-priority victim and a higher-priority pressure Instance. Use a VRAM
budget or Instance limit that cannot keep both resident, always-on disabled,
idle unload longer than the test, autoload enabled, and active-request
protection enabled. Do not disturb Ollama or the main Akho stack. Management
stays on loopback, and inference and management credentials stay separate in
local environment variables, never in evidence or git.

The management status route is explicit because it must match the deployed
LlamaRack build. Set `LLAMARACK_INSTANCE_STATUS_URL_TEMPLATE` to the loopback
management URL containing `{slug}`, after confirming it in that build. The
harness accepts a state at `state`, `status`, `runtime_state`, or
`runtime.state`, including inside an Instance list matched by slug.

Dry run first:

```sh
python3 scripts/pressure_eviction.py --dry-run \
  --victim victim-slug --pressure pressure-slug \
  --victim-priority 1 --pressure-priority 10 --capacity-instances 1 \
  --vram-budget-mib 1024 --victim-vram-mib 900 --pressure-vram-mib 900 \
  --output pressure-eviction-evidence.json
```

Live run, only in the isolated project and only after confirming the GPU is
free:

```sh
LLAMARACK_INFERENCE_API_KEY=... \
LLAMARACK_MANAGEMENT_API_KEY=... \
LLAMARACK_INSTANCE_STATUS_URL_TEMPLATE='http://127.0.0.1:18888/.../{slug}' \
LLAMARACK_INSTANCE_STOP_URL_TEMPLATE='http://127.0.0.1:18888/.../{slug}/stop' \
python3 scripts/pressure_eviction.py --confirm-pressure \
  --base-url http://127.0.0.1:18888 \
  --victim victim-slug --pressure pressure-slug \
  --victim-priority 1 --pressure-priority 10 --capacity-instances 1 \
  --vram-budget-mib 1024 --victim-vram-mib 900 --pressure-vram-mib 900 \
  --output pressure-eviction-evidence.json
```

PASS requires all of: private base, status, and stop URLs so credentials
never go to public hosts, both Instances discovered, exact slug state
matches with no fallback, victim warm and READY, active streaming victim
first non-empty content chunk proven before pressure, victim READY immediately before pressure, pressure Instance READY by exact slug, active request completes, pressure
request succeeds, victim state becomes strictly UNLOADED or EVICTED with
exact victim slug in strict EVICTED state, cause evidence naming resource pressure, capacity, VRAM or memory eviction without idle, manual stop or timeout, pressure and eviction timing, VRAM snapshots before, victim ready, active, after pressure and after eviction, victim reload timing to READY, and cleanup restores both Instances to their exact initial states, with STOPPED, IDLE, UNLOADED and EVICTED not interchangeable. UNLOADED, STOPPED and IDLE do not prove eviction. Active SSE must end with data: [DONE], premature EOF fails. Initial and post-pressure causes and transition markers are compared, so a stale last_transition_reason cannot pass. VRAM budget and both Instance estimates must be positive integers and are rejected before any network request otherwise. Redirects are never followed, so inference and management keys cannot cross origin, host or scheme downgrade. Evidence
records priority, VRAM budget or capacity, and GPU resource snapshots.
Anything else is FAIL. Mock and dry-run results are not live proof. Record
the JSON evidence, exact Instance settings, and cleanup state in issue #3.
## Stage 6 deployment hardening, 2026-12-30

- Static checks PASS through scripts/verify-deployment.sh: loopback
  management bind, pinned LlamaRack digest, command registration disabled,
  concurrency cap present, no-new-privileges, no downstream MCP or
  spawn_agent_task config, no public port mapping, no secret values in
  example config.
- Swarm container drops all Linux capabilities. Both services set
  no-new-privileges. Dashboard stays disabled because -ui is never passed.
- Review fix 2026-12-30: merged current devel so the Stage 3
  -allow-agent-tasks=false patch is preserved. scripts/test-tool-exposure.sh
  builds and runs the swarm image isolated and asserts actual MCP
  tools/list exposure. Restart smoke found the swarm daemon lock file
  persisting in the container layer and blocking restart; compose sets
  HOME=/tmp with tmpfs /tmp so the lock is ephemeral while scratch stays on /data.

## Swarm state and restart behavior

Only the daemon lock is runtime state. Compose passes
`-lock-path /tmp/daemon.lock` and mounts `/tmp` as tmpfs, so a stale lock
cannot survive container restart or recreate. HOME is `/data/home`, on the
persistent `data/swarm` bind mount. Scratch, discovered hosts, registered
downstream MCP servers, and the daemon log use explicit persistent paths:
`/data/scratch.db`, `/data/hosts.db`, `/data/mcp-servers.db`, and
`/data/daemon.log`. Task and session registries remain in memory and are
empty after restart. The authenticated `/admin/health` healthcheck reads
`LOCAL_SWARM_API_KEY` from the container environment; the rendered Compose
healthcheck contains the variable reference, not its value.

Issue #5 gates were demonstrated on the target deployment on 2026-12-30:
live restart, scratch persistence across recreate, and failure reporting
PASS, and PR #11 merged.
