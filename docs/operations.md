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
