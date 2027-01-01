# Architecture and compatibility audit

Stage 0 report, 2026-12-30. No application implementation in this stage.
Sources were read live on ai-pc. Upstream code was read as text only in this
audit; running or building upstream code is a later stage gate.

## Current policy, 2027-01-01

LlamaRack (llama.cpp) is the default local inference route. Ollama is
deprecated and legacy explicit only: no Ollama service or port exists in
this deployment, Akho onboarding and default selection prefer
LlamaRack/llama.cpp, and Ollama is reached only through an explicitly
configured provider or endpoint. Statements below dated 2026-12-30 that
describe Ollama handling as unchanged, or an Ollama fallback as retained,
are the Stage 0 audit record and are superseded by this policy. The
private network is named akho-inference and may be pre-created empty by
the meta stack; start order either way is supported. Secrets stay in the
local .env file and Akho secret storage, never in committed config.

## Selected versions

| Component | Selected pin | Source |
|---|---|---|
| Akho backend | devel b47d06cb109792561e0aaa2ecf87ff6b89513e04 | https://github.com/bhomaidan1990/akho-backend |
| LlamaRack | release v1.0.3, image ghcr.io/brantje/llamarack:v1.0.3-cuda, digest sha256:eea4d16c1b0116428357c2cb14e999d53318b70beb950c96e769a0fde836c0a1, upstream main read at 9f16dfea77576c4d2503abd451496d15dc6bf128 | https://github.com/brantje/LlamaRack |
| local-swarm-mcp | upstream main read at 72d8ac9ed53abc8a9293183190078c58a2037112, latest release v0.2.0, README status v0.5, build from pinned commit in Stage 3 | https://github.com/jhonsferg/local-swarm-mcp |
| llama.cpp | bundled and managed by LlamaRack image, exact build identity from authenticated GET /api/v1/system at runtime | https://github.com/ggml-org/llama.cpp |

Note: image tag 1.0.3-cuda without the v prefix did not resolve in the
registry check on 2026-12-30. Tag v1.0.3-cuda resolved and matched the
latest-cuda digest at check time. Deploy by digest.

## Responsibility matrix

| Component | Owns | Does not own |
|---|---|---|
| Akho backend | Planning, decomposition, routing, eligibility, admission, priority, concurrency, authoritative worker registry and journal, result validation, parent orchestration | GPU placement, model residency, llama-server processes |
| akho-inference | Compose deployment, private network, volumes, secret templates, swarm image packaging, smoke tests, benchmarks | Agent orchestration, provider logic, worker state |
| LlamaRack | GGUF model registry, durable Instances, llama-server workers, GPU placement, VRAM eviction, load and unload, OpenAI-compatible /v1 gateway, inference API keys, management auth | Task decomposition, Akho worker state |
| local-swarm-mcp | Delegated bounded execution, background tasks, sessions, scratch store, context utilities, per-backend concurrency safety | Planning, workspace work, authoritative task persistence |
| llama.cpp | GGUF inference inside LlamaRack-managed workers | Lifecycle policy |
| Native Akho subagents | Workspace access, code editing, review, testing, verification | Local inference lifecycle |

## Akho backend audit at devel b47d06c

Extend, do not duplicate:

- Plan and Act: internal/plan/planMarkdown.ts carries PLAN.md between fresh
  sessions. internal/subagents/decompositionPlan.ts, sequentialExecution.ts,
  writePlan.ts and orchestrationRuntime.ts already decompose and sequence
  work. Delegation must plug into that flow, not move decomposition to swarm.
- Worker registry and journal: subagents/journal.ts is an append-only,
  versioned, fsynced JSONL WorkerJournal with replay, reconcile, interrupted
  marking, checkpoints and manual-review classification for unknown side
  effects. It restores inspectable state and does not auto-resume execution.
  This stays authoritative. External swarm task IDs belong on Akho worker
  records, never as a second task database.
- Admission and concurrency: internal/subagents/admission.ts ReservationManager
  does atomic all-or-nothing reservations across named pools, conservative
  capacity one for untrusted telemetry, idempotent release. Reuse it for the
  one-concurrent delegated request pool. internal/config/sharedConfig.ts has
  localRequestLimit 1 to 10, a client-side limit only.
- Providers: llm/llms/index.ts LLMClasses registry, llm/llms/OpenAI.ts and
  OpenAI-compatible tests, llm/llms/LlamaCpp.ts for native llama.cpp
  /completion, llm/llms/Ollama.ts plus config/customProvider.ts and
  host/main/providerSettings.ts for Ollama native /api/tags discovery and
  custom OpenAI-compatible model registration. LlamaRack is an
  OpenAI-compatible /v1 service, so Stage 4 should reuse the OpenAI provider
  path and custom provider registration first, adding only LlamaRack naming,
  capability metadata, health and tests that are actually missing.
- Ollama assumptions at audit time: provider ollama, AUTODETECT through
  /api/tags, SSH device origin handling, context from live Ollama
  metadata. Superseded 2027-01-01: LlamaRack is the default route,
  Ollama is deprecated legacy explicit only, OLLAMA_URL stays Ollama
  only and is never a default, and SSH device connect is
  provider-generic with Ollama only when explicitly selected.
- MCP: context/mcp/MCPConnection.ts uses StreamableHTTPClientTransport from
  @modelcontextprotocol/sdk, with streamable-http, sse, stdio and websocket
  handling, auth headers, session recovery in context/mcp/mcpSessionRecovery.ts
  and internal/context/mcp/mcpSessionRecovery.ts, presets in
  internal/context/mcp/mcpPresets.ts, manager in context/mcp/mcpManager.ts.
  Stage 4 registers local-swarm-mcp through this manager and preset path. No
  second MCP client.
- Context and compression: compression/ and internal context code already
  handle compaction and token accounting. Swarm estimate_tokens and
  compact_context are optional utilities, not a replacement.

## LlamaRack audit

- Official NVIDIA deployment is docker-compose.yml plus
  docker-compose.nvidia.yml, image ghcr.io/brantje/llamarack with a CUDA tag,
  GPU reservation through NVIDIA Container Toolkit, environment
  NVIDIA_VISIBLE_DEVICES and NVIDIA_DRIVER_CAPABILITIES=compute,utility.
- Container listens on :8000 internally, upstream compose maps host 8888.
  Akho deployment must not publish that port publicly; management is loopback
  only and inference is private-network only.
- Persistence: /config for manager SQLite database, config and stored
  credentials, mode 0700 directory and 0600 database files; /models for GGUF
  artifacts. Host /proc is mounted read-only at /host/proc for GPU telemetry.
- Model versus Instance: a Model is a GGUF artifact plus reusable defaults.
  An Instance is one durable llama-server configuration. The Instance slug is
  the exact public OpenAI model ID. Stopped Instances stay addressable and can
  autoload on request. Concurrent requests for one stopped Instance share one
  startup operation.
- Lifecycle: launch, stop, restart, kill, duplicate, reconfigure, logs,
  delete, always-on, on-demand, idle unload, resource-pressure eviction with
  active-request protection, GPU placement, tensor split, CPU offload,
  Instance priority. Always-on and evictable are separate settings.
- API: GET /v1/models, GET /v1/models/{model}, POST /v1/chat/completions,
  POST /v1/completions, Responses API routes, embeddings, audio
  transcriptions, plus llama.cpp extensions. Capability depends on the
  bundled llama.cpp build and Instance config.
- Auth: inference API uses manager-generated bearer API keys, separate from
  management authentication. Management supports local accounts, bearer and
  OIDC. Health is GET /health. Metrics at /metrics can have its own bearer
  token. Secrets are stored server-side and not returned as plaintext.
- Workers: private llama-server ports from LLAMARACK_WORKER_PORT_START,
  default 10000, bind 127.0.0.1 inside the container. LLAMARACK_LLAMA_SERVER
  defaults to /app/llama-server. Verify with llama-server --list-devices in
  the intended image during Stage 1.
- License: MIT, Copyright (c) 2026 LlamaRack contributors. See
  THIRD_PARTY_NOTICES.md.

## local-swarm-mcp audit

- Go service, no official Docker deployment found in README. Releases are
  binaries and source build is go build ./cmd/local-swarm-mcp, Go 1.27 or
  newer. Stage 3 builds one small dedicated image from the pinned commit.
- Transports: stdio by default, Streamable HTTP at /mcp with
  -transport http, -http-addr, -api-key bearer token required unless
  -insecure-no-auth on loopback only. Dashboard is opt-in with -ui and stays
  disabled in Akho deployment.
- Backend config: static backends list with name, base_url and model in YAML
  or JSON, or -backend-url and -backend-model flags. Backends speak OpenAI
  /v1/chat/completions and /v1/models. Host discovery through Ollama
  /api/tags is Ollama-only and must not be used for LlamaRack; LlamaRack is a
  static backend with the exact Instance slug as model.
- Concurrency: -max-concurrent-per-backend, default 4, 0 means unlimited.
  Akho deployment sets it to 1 initially. Akho admission still runs first.
- Tools: list_backends, health_check, delegate_task, spawn_task, task_status,
  wait_task, cancel_task, list_tasks, create_session, send_message,
  session_history, close_session, list_sessions, scratch_set, scratch_get,
  scratch_list, scratch_delete, estimate_tokens, compact_context,
  classify_task_risk. Task states include pending, running, completed,
  failed and cancelled.
- Persistence: scratch store is persistent bbolt at -store-path. Host and
  downstream-server registration store is persisted. Background task registry
  and session registry are in-memory process state: after a swarm restart,
  external task IDs can disappear and Akho must mark those workers
  interrupted, never completed. Sessions keep only the most recent 40 history
  messages.
- Autonomous agents: spawn_agent_task can call downstream MCP tools in a loop
  when mcp_servers are configured, with an enforced tool filter and 16 KiB
  tool-result cap. Akho deployment configures no downstream MCP servers, sets
  -allow-command-registration false, and Akho withholds spawn_agent_task and
  list_available_agent_tools from model-facing tools initially.
- License: MIT, Copyright (c) 2026 jhonsferg. See THIRD_PARTY_NOTICES.md.

## Compatibility matrix

| Boundary | Verdict | Evidence and risk |
|---|---|---|
| LlamaRack /v1 to local-swarm-mcp backend | Compatible in contract | Both use OpenAI /v1/chat/completions and /v1/models. Swarm model must equal the exact LlamaRack Instance slug. Live proof is Stage 3 gate. |
| LlamaRack /v1 to Akho provider | Compatible in contract | Akho already has OpenAI provider and custom OpenAI-compatible registration. Discovery is GET /v1/models with bearer key. Live proof is Stage 4 gate. |
| Swarm /mcp to Akho MCP client | Compatible in contract | Swarm serves Streamable HTTP at /mcp with bearer auth. Akho MCPConnection already uses StreamableHTTPClientTransport with headers and recovery. |
| Bearer auth | Compatible | LlamaRack inference keys, swarm -api-key and Akho secret references are separate credentials. Management credentials never go to agents. |
| Instance slug | Exact match required | Slug is the public model ID in LlamaRack, swarm backend model and Akho model selection. No stored placeholder model names before live discovery. |
| LFM and GGUF | Unproven | LlamaRack registers GGUF files and reads metadata, tokenizer and chat template come from the artifact. Ollama internal blobs are not assumed importable. Stage 2 must qualify one real artifact. |
| Pascal GTX 1070 Max-Q and CUDA 12 | Unproven, highest hardware risk | Target is Alienware GTX 1070 Max-Q 8 GB, driver 555.42.02 reported at task start. CUDA 12 support for Pascal compute capability 6.1 depends on the bundled llama.cpp build flags. Stage 1 must test the intended image on the GTX and report separately from ai-pc RTX 4000 Ada proof. |
| Licenses | Compatible with attribution | LlamaRack MIT, local-swarm-mcp MIT, llama.cpp MIT. Akho proprietary license covers Akho code and deployment config, not upstream code. |

## Risks and mitigations

1. Pascal CUDA incompatibility stops Alienware qualification in Stage 1.
   Mitigation: test intended image device listing first, keep ai-pc proof
   separate, never claim GTX pass from RTX pass.
2. No compatible small GGUF artifact or VRAM pressure from already loaded
   models. Mitigation: check VRAM before any load, one Instance, one
   concurrent request, conservative context, no huge downloads.
3. Swarm task and session loss on restart. Mitigation: Akho journal is
   authoritative, lost external tasks become interrupted, retry only safe
   idempotent work, no duplicate submission.
4. Credential leakage through compose, config or logs. Mitigation: env and
   secret files outside git, placeholders in .env.example, private network,
   loopback management, separate inference and MCP keys.
5. spawn_agent_task permission bypass. Mitigation: no downstream MCP config,
   command registration disabled, Akho tool policy withholds the tool.
6. Duplicate orchestration. Mitigation: deterministic Akho eligibility,
   thin adapter, existing admission and journal, swarm stays execution only.
7. Upstream drift. Mitigation: pin LlamaRack by digest, swarm by commit,
   record build identity at runtime, upgrade only through a new stage PR.

## Gate

Stage 0 gate: PASS for audit and contract from live sources. Live runtime,
model, GTX and delegation gates remain for Stages 1 to 7 and are not claimed
here.
