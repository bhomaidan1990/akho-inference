# Baseline Ollama benchmark specification (historical)

Current policy, 2027-01-01: LlamaRack (llama.cpp) is the default local
inference route and Ollama is deprecated legacy explicit only. This
specification is retained as the Stage 7 benchmark history.

Stage 7 compared LlamaRack plus local-swarm-mcp against this Ollama
baseline. No result is claimed in Stage 0.

## Comparable environment

Record for every run: host, GPU, driver, VRAM total and used before the run,
RAM, model artifact name and hash, quantization, context length, generation
parameters, prompt set version, runtime version and image digest, concurrency,
and whether the model was cold or warm. Where the Ollama artifact and the
GGUF artifact are not identical, state the difference and do not present the
comparison as directly equivalent.

## Prompt set

Fixed bounded tasks, at least three repeats each: summarization of a fixed
log excerpt, formatting a fixed table, text transformation, classification
with a fixed label set, structured extraction to JSON with a schema, and
lightweight analysis with a checkable answer. Keep prompts in the benchmark
harness with hashes, never with secrets or private workspace content.

## Metrics

- Cold load time, warm latency, time to first token, tokens per second from
  provider counters where available, wall-clock figures labeled estimates.
- VRAM and RAM before, during and after, CPU offload evidence, model switch
  time, idle unload behaviour.
- Orchestration: admission queue wait, delegation overhead, submit latency,
  completion time, cancellation latency, recovery time, interactive latency
  while one background delegated task runs.
- Quality: completion rate, correctness against expected answers, structured
  output validity, instruction adherence, repeatability across repeats,
  failure and timeout rates.

## Decision rule

Historical Stage 7 rule: retain only if the agreed workload runs without
GPU out of memory, interactive latency stays acceptable with one
concurrent delegated request, and delegated task quality is not worse
than the Ollama baseline on the fixed prompt set. Superseded as current
policy on 2027-01-01: LlamaRack is the default route, Ollama is legacy
explicit only with no fallback commitment, and cloud providers are
preserved either way.
