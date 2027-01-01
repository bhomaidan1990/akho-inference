# akho-inference

Independent deployment repository for the Akho local inference and delegation
layer. It composes existing services, with no combined custom inference image.

Current policy, 2027-01-01: LlamaRack (llama.cpp) is the default local
inference route. Ollama is deprecated and legacy explicit only: it is not a
service in this compose file, no Ollama port is published, and Akho reaches
Ollama only when a user explicitly configures it. Dated benchmark and stage
results that mention an Ollama fallback are history, not current policy.

Status: Stages 0 to 7 merged, including live LlamaRack qualification,
local-swarm delegation, eviction and restart-lock proof recorded in
docs/operations.md and docs/benchmark-report.md. Isolated health, models
and inference proof on a fresh machine remains per-deployment verification,
see docs/deployment.md. See GitHub issues with the [inference][stage-N]
prefix.

Ownership: this repository owns inference deployment, compose, networking,
storage, operational tests and benchmarks. akho-backend owns provider, MCP,
delegation, routing, scheduling and worker state.

Network and start order: services join the private Docker network named
akho-inference. The meta stack may pre-create that network empty before this
deployment starts; this compose file reuses the named network, so either
start order works and neither stack needs the other running first.
Inference is http://llamarack:8000/v1 and MCP is
http://local-swarm-mcp:8090/mcp inside that network. Management binds host
loopback only.

Secrets stay in the local .env file (gitignored, owner-only) and in Akho
secret storage as secret references. No secret value is committed, and
agents never receive management credentials.
