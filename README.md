# akho-inference

Independent deployment repository for the Akho local inference and delegation
layer. It composes existing services, with no combined custom inference image.

Status: Stage 0 audit complete. See docs/architecture.md,
docs/integration-contract.md and docs/benchmark-baseline.md. Later stages land
in sequential pull requests. See GitHub issues with the [inference][stage-N]
prefix.

Ownership: this repository owns inference deployment, compose, networking,
storage, operational tests and benchmarks. akho-backend owns provider, MCP,
delegation, routing, scheduling and worker state.
