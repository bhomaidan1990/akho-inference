# Benchmark report and migration decision

## Status, 2026-12-30

Live benchmark: NOT RUN. No LlamaRack Instance, GGUF artifact, or GTX 1070
CUDA qualification exists yet, and ai-pc VRAM was occupied by an existing
Ollama process that must not be disturbed. No performance, quality, or
migration claim is made from harness code alone.

## Harness

benchmark/run.py plus benchmark/prompts.json run the fixed bounded prompt set
against any OpenAI-compatible /v1 endpoint, three repeats by default,
temperature 0, max tokens 256, recording pass or fail per case, wall-clock
seconds labeled as wall clock, provider usage when returned, and output size.
Run it once for LlamaRack with the exact Instance slug and once for the
Ollama baseline /v1 endpoint with the closest identical artifact, recording
artifact, quantization, context, hardware, driver, VRAM before and during,
cold versus warm state, and every difference that breaks equivalence.

## Results table, to fill from live runs

| Metric | LlamaRack plus swarm | Ollama baseline | Verdict |
|---|---|---|---|
| Cold load seconds | NOT RUN | NOT RUN | pending |
| Warm latency seconds | NOT RUN | NOT RUN | pending |
| Time to first token | NOT RUN | NOT RUN | pending |
| Tokens per second, provider counters | NOT RUN | NOT RUN | pending |
| VRAM MiB during | NOT RUN | NOT RUN | pending |
| RAM MiB during | NOT RUN | NOT RUN | pending |
| Concurrent request behaviour | NOT RUN | NOT RUN | pending |
| Model switch and idle unload | NOT RUN | NOT RUN | pending |
| Delegation overhead and cancellation | NOT RUN | n/a | pending |
| Interactive latency during background task | NOT RUN | NOT RUN | pending |
| Task quality pass rate, fixed prompts | NOT RUN | NOT RUN | pending |
| GPU out of memory events | NOT RUN | NOT RUN | pending |

## Decision

Adjust and keep evaluating. Do not retain as proven, do not reject, and do
not retire Ollama. Ollama stays the fallback and cloud providers stay
available. The retain decision requires the Stage 1 GTX gate, Stage 2
Instance qualification, Stage 3 delegation proof, and measured rows above
showing no GPU out of memory, acceptable interactive latency with one
concurrent delegated request, and delegated task quality not worse than the
Ollama baseline on the fixed prompt set.
