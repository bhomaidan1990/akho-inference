# Deployment conventions and Stage 1 qualification

## Conventions

- One private Docker network, akho-inference, for LlamaRack, local-swarm-mcp
  and the Akho backend when it joins. No public inference or MCP ports.
- LlamaRack management binds host loopback only, 127.0.0.1:8888 by default.
  Inference http://llamarack:8000/v1 and MCP http://local-swarm-mcp:8090/mcp
  are reachable only inside the private network.
- Persistent bind volumes under ./data: config for LlamaRack manager state,
  models for GGUF artifacts, swarm for bbolt scratch and registration store.
  data/ and .env are gitignored.
- Restart policy unless-stopped for both services, container healthchecks,
  no dashboard, no command registration, no downstream MCP servers.
- Images pinned by digest or commit. LlamaRack official image unchanged.
  local-swarm-mcp built from a pinned upstream commit in Stage 3.
- Secrets live in local .env or secret files with owner-only permissions.
  .env.example contains placeholders only. Inference, MCP and management
  credentials are separate. Agents never receive management credentials.
- Initial resource profile: one active Instance, shared compatible Instance,
  one concurrent local or delegated request, conservative idle unload.

## Stage 1 results, 2026-12-30

### ai-pc, implementation machine

- Load 0.02, 31 GiB RAM, Docker 29.10.0, Compose v2.35.1.
- GPU NVIDIA RTX 4000 Ada Generation, 20475 MiB, 16595 MiB used by an
  existing Ollama llama-server process that was not disturbed, driver
  550.163.01, compute capability 8.9.
- NVIDIA Container Toolkit present, nvidia Docker runtime present.
- Minimal CUDA container PASS: nvidia/cuda:12.6.3-base-ubuntu24.04 digest
  sha256:c87e78933f4c16e3272123bf2f75537306596d0fbaa395a29696a22786e5ee0e
  ran nvidia-smi inside the container and saw the RTX 4000 Ada.
- This proves container GPU access on ai-pc. It is not a llama.cpp inference
  workload and it is not GTX 1070 proof.

### Alienware, target hardware

- Load about 3.66, 31 GiB RAM, Docker 29.10.2, Compose v5.8.1, Akho stack
  running and not disturbed.
- GPU NVIDIA GeForce GTX 1070 with Max-Q Design, 8192 MiB, 5603 MiB used,
  driver 555.42.02, compute capability 6.1, Pascal.
- NVIDIA Container Toolkit present. No CUDA or LlamaRack image present.
- GTX container gate: NOT RUN. Pulling and running the intended LlamaRack
  CUDA image on the busy target machine, with 5603 MiB VRAM already used,
  was not safe to claim as a minimal check in this run. Host prerequisites
  PASS, Pascal CUDA runtime compatibility remains unproven.
- Stop condition stays open: if the GTX 1070 cannot reliably use the
  selected CUDA runtime, Alienware qualification stops at Stage 1 and later
  stages must not claim Alienware readiness. ai-pc implementation proof
  continues per instruction, labeled as RTX proof only.

### Gate summary

| Gate | Result |
|---|---|
| ai-pc host prerequisites | PASS |
| ai-pc container GPU access | PASS |
| Alienware host prerequisites | PASS |
| GTX 1070 Pascal CUDA container | NOT RUN |
| LlamaRack llama-server device listing | NOT RUN |
| CUDA inference workload | NOT RUN |

Run scripts/qualify-gpu.sh on the target host, then the Stage 2 smoke test,
to close the NOT RUN gates.

## Live GTX 1070 qualification, 2026-12-30 evening

Alienware host recheck PASS: load 0.66, 31 GiB RAM with 19 GiB available,
1.4 TiB disk free, Docker 29.10.2, Compose v5.8.1, NVIDIA Container Toolkit
1.20.3, GTX 1070 with Max-Q Design 8192 MiB, 3453 MiB used, 4655 MiB free,
driver 555.42.02, compute capability 6.1. Akho, Penpot and Ollama were not
disturbed. Ollama held 3441 MiB VRAM throughout.

- CUDA container PASS: pinned nvidia/cuda:12.6.3-base-ubuntu24.04 digest
  sha256:c87e78933f4c16e3272123bf2f75537306596d0fbaa395a29696a22786e5ee0e
  ran nvidia-smi inside the container and saw the GTX 1070 Max-Q, 8192 MiB,
  driver 555.42.02, compute capability 6.1.
- LlamaRack image PASS for device discovery: official
  ghcr.io/brantje/llamarack:v1.0.3-cuda digest
  sha256:eea4d16c1b0116428357c2cb14e999d53318b70beb950c96e769a0fde836c0a1
  pulled on Alienware. Bundled llama.cpp is build b10853, commit 9dcf84e5a,
  CUDA 12.8 runtime in the image. /app/llama-server --list-devices reported
  CUDA0: NVIDIA GeForce GTX 1070 with Max-Q Design, 8107 MiB, 4564 MiB free.
- CUDA inference workload FAIL on the current host driver: with a real GGUF
  Instance on CUDA0 and n-gpu-layers 999, llama-server aborted during startup
  with CUDA error: the provided PTX was compiled with an unsupported
  toolchain. The same failure occurred with n-gpu-layers 0 while CUDA0 was
  still selected, because CUDA initialization itself hits the PTX error.
  This is a proven driver and toolchain incompatibility, not a model or
  compose error: image CUDA is 12.8, host driver is 555.42.02.
- CPU diagnostic, not GPU proof: with NVIDIA_VISIBLE_DEVICES and
  CUDA_VISIBLE_DEVICES emptied in a qualification-only override, the same
  Instance served sane chat, streaming, cancellation recovery, unload and
  autoload reload on CPU. VRAM stayed at the Ollama baseline. This proves
  the deployment and model path, and must not be presented as GTX proof.

Gate summary update:

| Gate | Result |
|---|---|
| Alienware host prerequisites | PASS |
| GTX 1070 Pascal CUDA container | PASS |
| LlamaRack llama-server device listing | PASS, CUDA0 GTX 1070 |
| CUDA inference workload on GTX | FAIL, PTX unsupported toolchain with driver 555.42.02 and image CUDA 12.8 |

Stop condition is active for Alienware GPU inference until the host NVIDIA
driver is updated to a version supporting the image CUDA 12.8 PTX, or a
different pinned LlamaRack image with an older CUDA toolchain is qualified.
No driver change, reboot, custom image rebuild or LlamaRack wrap was done in
this run. Ollama fallback remains required.
