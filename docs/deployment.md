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
