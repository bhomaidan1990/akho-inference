# Integration contract

## Endpoints and auth

| Service | Internal endpoint | Auth | Exposure |
|---|---|---|---|
| LlamaRack inference | http://llamarack:8000/v1 | Bearer inference API key, separate from management | Private Docker network only |
| LlamaRack management | http://127.0.0.1:8888 on host when enabled | LlamaRack management account | Host loopback only, never to agents |
| LlamaRack health | GET /health on internal port 8000 | None documented | Private network and container healthcheck |
| local-swarm-mcp | http://local-swarm-mcp:8090/mcp | Bearer token from Akho secret storage | Private Docker network only |
| Ollama (deprecated, legacy explicit only) | Only an explicitly configured OLLAMA_URL, provider, or SSH device endpoint | Existing Akho legacy handling | Never default, never published by this deployment |

Ports are deployment defaults from upstream docs and may be changed in
compose, but public exposure may not be added.

Network and start order: the private network is named akho-inference.
The meta stack may pre-create it empty before this deployment starts, and
this compose file reuses the named network, so either start order works.
Secrets stay in the local .env file and Akho secret storage; config
carries secret references only.

## Provider configuration

- Akho model entry: provider llamarack by default (AKHO_LLAMARACK_URL
  selects the endpoint, default http://llamarack:8000/v1 on the backend
  network), model equal to the exact Instance slug discovered from
  GET /v1/models, apiKey only as the LLAMARACK_INFERENCE_API_KEY secret
  reference from Akho secret storage or the local .env file. Ollama
  entries exist only when explicitly configured as legacy.
- No hardcoded or stored model name before live discovery. A disconnected
  LlamaRack publishes no placeholder models.
- Capability metadata comes from live discovery and Instance config: context
  length, streaming, tool support and embedding support are not assumed.
- Cancellation propagates the Akho AbortSignal to the HTTP request. Errors
  normalize to provider unavailable, auth failed, model not found, context
  exceeded, timeout, or cancelled, preserving the upstream status code.

## Instance identity

Placeholder aliases are not model identity. An Instance slug and display
name are derived from live metadata only, never from a machine, provider,
or fleet position: model file and name, architecture and parameter size
from GGUF metadata, quantization, configured context, parallel slots, and
the discovered device set. The slug shape is
`<model>-ctx<context>-p<parallel>-<devices>-r<replica>`, for example a
model slug ending in `-ctx32768-p1-cuda0-r1`. The display name carries the
same facts in readable form, including replica number. Architecture and
parameter size are prepended or appended when the model name does not
already carry them, and quantization is appended when absent, so the rule
stays generic across models and providers.

Duplicate Instances of one model with identical context, parallel, and
devices differ only by replica ordinal. Existing meaningful replica
numbers are never renumbered, and a new duplicate takes the next unused
ordinal above the current maximum for that base slug, so a deleted
replica number is not reused while a sibling remains. The stable identity
for backend and frontend records is endpoint plus the LlamaRack Instance
UUID, which a rename preserves. The slug is the exact public model ID for
inference and swarm selection, and the display name is presentation only.
Backend and frontend must key workers, affinity, and history by endpoint
plus Instance UUID, show display name plus slug, and treat a slug change
as a rename of the same Instance, not as a new model. No stored model
name is published before live discovery, and a disconnected endpoint
publishes no placeholder models.

`scripts/model_identity.py plan` prints this identity mapping from live
management metadata without loading a model. Migration, verification, and
rollback are in docs/operations.md.

## MCP registration

- Server name: local-swarm-mcp. Type: streamable-http. URL:
  http://local-swarm-mcp:8090/mcp from the backend network.
- Authorization header is a secret reference resolved by existing Akho secret
  storage at connect time. The workspace file never contains the token.
- Workspace trust, tool pinning, permission policy and session recovery are
  the existing MCP manager behaviour.
- Withheld tools initially: spawn_agent_task, list_available_agent_tools.
  Permitted delegation tools: health_check, list_backends, delegate_task,
  spawn_task, task_status, wait_task, cancel_task, list_tasks, session and
  scratch tools only where a named Akho consumer exists.

## Delegation request and response

Request from Akho adapter to swarm spawn_task or delegate_task:

```json
{
  "prompt": "bounded task text with explicit output format",
  "backend": "llamarack-local",
  "max_tokens": 1024,
  "temperature": 0.2
}
```

Response handling: Akho stores the returned external task ID on its worker
record, polls or waits through task_status and wait_task, then validates the
result text before incorporation. Empty, malformed, truncated or
format-invalid output is a failed delegated task, not a success.

## Worker state mapping

| Swarm state | Akho worker state | Rule |
|---|---|---|
| pending | pending | Admission already granted by Akho before submit |
| running | running | External status updates evidence, Akho journal stays authoritative |
| completed | completed only after validation | Validation failure becomes failed with provenance |
| failed | failed | Normalized error recorded |
| cancelled | cancelled | Result is never incorporated |
| wait timeout | timed out | Cancellation is requested, late result is discarded |
| task not found after restart | interrupted | History preserved, retry only safe idempotent work |

## Cancellation, retry, failure and recovery

- Akho cancellation updates the worker first, then calls cancel_task, then
  records the external cancellation result. Cancellation failure is explicit
  and does not resurrect the worker.
- Duplicate submission is prevented by Akho worker identity: one external
  task ID per worker attempt, recorded before polling starts.
- Partial submission failure, where submit may have succeeded but the ID was
  lost, marks the worker interrupted for manual review. No automatic resubmit.
- LlamaRack restart: inference requests fail as provider unavailable, swarm
  backend health reports failure, Akho workers fail or interrupt honestly.
- Swarm restart: scratch persists, tasks and sessions do not. Lost external
  IDs become interrupted.
- Backend restart: journal replay restores inspectable worker state and marks
  non-terminal workers interrupted. Execution is never auto-resumed.

## Ownership boundaries

Akho decides what work happens and who performs it. local-swarm-mcp provides
delegated local-model execution. LlamaRack decides which models run and how
GPU resources are allocated. llama.cpp performs inference. Each boundary is
enforced by config and tests in Stages 4 to 6, not by prompt text alone.
