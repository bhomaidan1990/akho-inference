# Deployment conventions and Stage 1 qualification

## Conventions

- Current policy, 2027-01-01: LlamaRack (llama.cpp) is the default local
  inference route. Ollama is deprecated legacy explicit only, is not a
  service in this compose file, and no Ollama port is published. Dated
  results below that mention an Ollama fallback are history.
- One private Docker network, akho-inference, for LlamaRack, local-swarm-mcp
  and the Akho backend when it joins. No public inference or MCP ports.
  The meta stack may pre-create the named network empty; this compose
  file reuses it, so start order either way works.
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
- Secrets live in the local .env file or secret files with owner-only
  permissions, and in Akho secret storage as secret references.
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

## Driver update and GTX rerun, 2026-12-30 night

Belal accepted Ubuntu driver 580.196 after the Ubuntu nvidia-driver-570
package proved transitional to nvidia-driver-580. Simulation removals were
limited to CUDA 12.5 metapackages and old 555 driver components, nvidia-prime
was kept, no kernel or full upgrade. nvidia-driver-580 580.196.11 installed
with graphical approval, DKMS built and installed for kernel 6.8.0-52-generic,
initramfs regenerated. Reboot waited until other Alienware work completed
PASS at 21:01 and was idle. After reboot driver 580.196.11 loaded, GTX 1070
Max-Q compute 6.1, 7 MiB used, Akho gateway 200, Penpot 200, Ollama
responding, all containers auto-restarted.

- CUDA container PASS: pinned CUDA 12.6.3 base digest saw GTX 1070 Max-Q,
  8192 MiB, 7 MiB used, driver 580.196.11, compute 6.1.
- LlamaRack device listing PASS: CUDA0 GTX 1070 Max-Q, 8107 MiB, 8008 MiB
  free, official v1.0.3-cuda image pinned by digest, llama.cpp b10853.
- CUDA inference workload PASS on GTX: Instance lfm2-5-gtx, manual CUDA0,
  n-gpu-layers 999, parallel 1, context 4096. Cold chat ready in 24.299s
  including first PTX JIT, warm chat 4 in 0.035s at 132 tok/s predicted,
  streaming PASS, llama-server used 908 MiB VRAM, total 917 MiB used.
- Lifecycle PASS: bad model 404, bad auth 401, cancellation recovery Alive,
  stop UNLOADED with VRAM back to 7 MiB, autoload reload reloaded in 1.263s,
  shared request shared in 0.030s, context probe 3513 prompt tokens PASS,
  idle unload at 300 to 330 seconds PASS with VRAM back to 7 MiB.
- NOT RUN at that date: resource-pressure eviction and active inference
  under pressure. Superseded: genuine upstream eviction PASS on
  2026-12-31, see docs/operations.md. That dated NOT RUN is history.
- Cleanup PASS: qualification container and network removed, Akho gateway
  200, Ollama responding with no loaded model, GPU baseline 7 MiB used.

Gate summary rerun:

| Gate | Result |
|---|---|
| Alienware host prerequisites | PASS |
| GTX 1070 Pascal CUDA container | PASS |
| LlamaRack llama-server device listing | PASS, CUDA0 GTX 1070 |
| CUDA inference workload on GTX | PASS, driver 580.196.11, image CUDA 12.8 |

Stage 1 completion gate is met. The earlier PTX failure was a host driver
incompatibility, resolved by the driver update. No custom image rebuild or
LlamaRack wrap was needed.

## Hardware qualification matrix, current status 2027-01-01

Current PASS and NOT RUN rows are separated. A single-GPU result, a mock,
or a dry run is not Jetson or multi-GPU proof. Unknown, stale, or
mismatched device identity fails closed.

| Host | Arch, GPUs discovered live | Driver, container GPU access | Device listing, inference, streaming, cancellation | Unload and reload, per-device VRAM | Concurrent agents, spanning placement, cleanup | Result |
|---|---|---|---|---|---|---|
| Alienware | x86_64, 1 GPU, GTX 1070 Max-Q 8192 MiB, rechecked 2027-01-01 | 580.196.11, CUDA container PASS | CUDA0 listing PASS, inference PASS, streaming PASS, cancellation PASS | Unload and reload PASS, llama-server 908 MiB, total 917 MiB in qualification | Concurrent agents on one GPU PASS in GPU scheduling proof, spanning NOT RUN (single GPU), cleanup PASS to 7 MiB baseline | PASS, single-GPU only |
| ai-pc | x86_64, 1 GPU, RTX 4000 Ada 20475 MiB, 78 MiB used before the 2027-01-01 qualification run | 550.163.01, CUDA container PASS | CUDA0 listing PASS, inference PASS, streaming PASS, cancellation PASS with server-side stop log evidence, Qwen3-Coder-30B-A3B UD-Q3_K_XL at ctx 32768, see docs/benchmark-report.md | Unload and reload PASS, VRAM peak 16479 MiB of 20475 MiB, cleanup back to 78 MiB baseline, Instance left UNLOADED with autoload on | Concurrent agents NOT RUN in this run, spanning NOT RUN (single GPU), cleanup PASS | PASS, single-GPU only |
| Jetson Thor, jetson-gym-cell | NOT RUN, one bounded TCP check through the Tailscale proxy timed out on 2027-01-01, no retry loop | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |
| Live multi-GPU host | NOT RUN, no multi-GPU host available in this run | NOT RUN | NOT RUN | NOT RUN | NOT RUN, mock per-device scheduling tests are not live proof | NOT RUN |

Matrix tooling: scripts/hardware_matrix.py discovers GPU count, index, UUID,
name, driver, compute capability and memory generically from nvidia-smi,
fails closed on unknown identity, compares container GPU UUIDs when a
locally present container image is declared (it never pulls), and emits
PASS, FAIL, or NOT RUN rows. Discovery rows never prove LlamaRack device
listing, inference, streaming, cancellation, unload and reload, concurrent
agents, spanning placement, or Jetson qualification; those rows stay
NOT RUN until their own live evidence exists. Rechecked on ai-pc
2027-01-02 with this tooling: x86_64, 1 GPU discovered live, container GPU
access PASS with matching UUID, multi-GPU NOT RUN, Jetson NOT RUN. That
recheck is discovery and container evidence only, not a new inference run.
Caller-supplied nvidia-smi files are parsed evidence only: gpu discovery,
container GPU access, single-GPU discovery, and multi-GPU discovery rows from
caller-supplied files are NOT RUN, never PASS, and a caller-supplied
multi-GPU file is not live multi-GPU proof. Every non-PASS row carries a
generic reason_code (for example insufficient_live_devices,
live_jetson_evidence_absent, caller_supplied_not_live_proof, or
live_evidence_absent) and the required_evidence that would close it, and
the matrix reports qualification_status plus the blocker gate list.
Qualification status is PASS only when every row PASSes. The
--require gate list option exits nonzero while any named gate is FAIL or
NOT RUN, so a Jetson or multi-GPU claim cannot pass on single-GPU or
caller-supplied evidence. Jetson remains NOT RUN while the Jetson host is
unavailable, with no retry loop, and live multi-GPU remains NOT RUN until
a multi-GPU host is qualified live.

Jetson gate, all required on the Jetson itself before any PASS claim:
live architecture and memory model discovery (unified memory recorded as
discovered, not assumed to behave like discrete VRAM), driver and container
runtime, container GPU access, LlamaRack device listing, a real inference
workload, streaming, cancellation, unload and reload, memory evidence,
concurrent agents, and cleanup restoring the exact initial state.

Multi-GPU gate, all required on one host with at least two GPUs discovered
live: per-device identity and VRAM evidence, placement on each device,
capacity on every target device for spanning requests, per-device queue
isolation so a blocked queue on one GPU does not block another, concurrent
agents across devices, spanning placement evidence, and cleanup restoring
exact initial states on every device.
