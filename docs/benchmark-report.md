# Benchmark report and migration decision

## Status, 2026-12-30 review fix

Live benchmark PASS on Alienware GTX 1070 Max-Q, driver 580.196.11.
Qualification corrected: Stage 1 GPU, Stage 2 LlamaRack Instance
lfm2-5-gtx, Stage 3 swarm delegation and Stage 4 Akho connectivity all
passed live before this benchmark. The earlier NOT RUN status in this
report was outdated.

Artifacts are not identical, so this is not a pure runtime comparison:
LlamaRack served LiquidAI LFM2.5-1.2B-Instruct Q4_K_M, context 4096.
Ollama served lfm2.5-thinking:latest, 1.2B Q4_K_M, a thinking variant
that spends tokens reasoning before answering. Same family, size and
quantization class, different tuning. Max tokens 1024 for both after a
first Ollama run at 256 produced empty content from reasoning alone,
recorded as an artifact difference, not an Ollama failure.

## Harness

benchmark/run.py plus benchmark/prompts.json, 8 bounded prompts
(summarization, formatting, structured extraction, classification, text
transformation, lightweight analysis), 3 repeats, temperature 0,
streaming time to first token probe, 2-way concurrency probe and
bad-model error probe. Wall-clock seconds, provider usage recorded in
the JSON evidence retained on Alienware.

## Results

| Metric | LlamaRack lfm2-5-gtx | Ollama lfm2.5-thinking | Verdict |
|---|---|---|---|
| Cold first request | 22.394 s incl model load | 4.488 s first, reasoning bound | LlamaRack cold load slower |
| Warm median latency | 0.134 s | 3.394 s | instruct artifact far faster on bounded tasks |
| Warm max latency | 0.289 s | 5.237 s | PASS |
| Streaming TTFT | 0.014 s, 35 chunks | 0.047 s, 425 chunks | PASS both |
| Task quality | 24/24 | 21/24 | LlamaRack PASS |
| Concurrency 2 wall | 0.457 s | 11.428 s | serialized queueing visible both |
| Bad model error | HTTP 404 | HTTP 404 | PASS both |
| VRAM during | 917 MiB llama-server | 1833 MiB total with both loaded | no OOM |
| Cancellation | PASS Stage 2 and 3 live | NOT RUN in benchmark | proven separately |
| Context 3513 tokens | PASS Stage 2 | NOT RUN in benchmark | proven separately |
| Idle unload | PASS by 330 s Stage 2 | expires_at observed | PASS |
| Resource-pressure eviction | NOT RUN, issue 3 open | n/a | remaining gate |
| Interactive latency during background | NOT RUN | NOT RUN | Stage 6 backend gate |

## Decision

Adjust and keep evaluating, Ollama fallback retained, cloud preserved.
Evidence supports LlamaRack plus local-swarm-mcp for bounded delegated
execution on the GTX: quality 24/24, warm median 0.134 s, no OOM,
spawn_agent_task absent. It does not yet support retiring Ollama:
cold load 22.4 s, pressure eviction NOT RUN, interactive priority proof
belongs to backend Stage 6, and the Ollama comparison artifact was a
thinking variant. Akho retains planning, dispatch, scheduling,
persistence, cancellation and result acceptance; local-swarm-mcp stays
bounded execution only.
