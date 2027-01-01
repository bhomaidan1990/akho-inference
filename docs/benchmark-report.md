# Benchmark report and migration decision

Current policy, 2027-01-01: LlamaRack (llama.cpp) is the default local
inference route and Ollama is deprecated legacy explicit only. The
measurements and the dated decision text below are retained as benchmark
history; "Ollama fallback retained" in those dated sections is no longer
current policy and must not be read as a fallback commitment.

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

## Expanded harness coverage

The ai-pc Stage 7 update expands the harness without changing the live
results above. It now records explicit benchmark configuration, caller-asserted cold-first
labeling when the caller unloads first, explicitly not verified by the
harness, warm statistics, per-kind success
and latency, mean, median, p95, maximum and standard deviation, provider
usage, wall-clock prompt and decode token rates, streaming TTFT defined as first non-empty content delta excluding headers, role and empty chunks, content and empty chunk counts, stream error and malformed event counts,
a configurable context probe, client stream cancellation after three content chunks with close timing and recovery, without claiming direct server-side stop verification, bad-model and bad-auth errors where only the expected client-error class passes and 3xx or 5xx fails, redirects never followed so the API key cannot cross origin, host or scheme downgrade, concurrency 1 single-request completion with no queue claim, an
interactive overlap hook that requires a background first content chunk before
the interactive request and does not prove Akho scheduler priority, RAM and NVIDIA VRAM
snapshots, correctness checks for exact text, word-boundary terms, exact JSON
object keys and typed values, and typed JSON arrays; latency statistics
include failed rows as well as passed rows,
and machine-readable JSON plus optional CSV rows. Delegation prompt kinds
are summarization, formatting, structured extraction, classification and
text transformation. Model names are explicit benchmark arguments, never
hardcoded product defaults.

Unit and mock-endpoint tests PASS on ai-pc. Expanded live probes ran on
Alienware GTX 1070 Max-Q with harness head b0f93df on 2026-12-30.
Evidence retained on Alienware as
46-benchmark-expanded-llamarack-b0f93df.json and
47-benchmark-expanded-ollama-b0f93df.json plus CSV rows.

Expanded live results, 8 prompts, 3 repeats, concurrency 1, cold first
after unloading the other runtime:

| Metric | LlamaRack lfm2-5-gtx | Ollama lfm2.5-thinking |
|---|---|---|
| Correctness | 12/24 | 18/24 |
| Cold first | 1.485 s | 4.339 s |
| Warm median | 0.130 s | 3.931 s |
| Warm p95 | 0.239 s | 7.110 s |
| Decode tok/s median, wall | 133.86 | 143.93 |
| Prompt tok/s median, wall | 239.06 | 8.50 |
| Streaming TTFT, first content | 0.014 s, 33 content chunks | 2.977 s, 29 content chunks, 396 empty reasoning chunks |
| Context probe | 3490 prompt tokens, 1.532 s, correctness FAIL | 3490 prompt tokens, 1.537 s, correctness FAIL |
| Cancellation | client close after 3 content chunks, recovery correctness FAIL, server stop NOT RUN | no content before cancel at 7.240 s, recovery correctness FAIL, server stop NOT RUN |
| Bad model | HTTP 404 PASS | HTTP 404 PASS |
| Bad auth | HTTP 401 PASS | success, FAIL, local Ollama has no auth |
| Concurrency 1 | 0.241 s, correctness FAIL | 3.190 s, correctness FAIL |
| Interactive overlap hook | background active, interactive 7.316 s, endpoint only, scheduler priority NOT RUN here | background active, interactive 0.479 s, endpoint only, scheduler priority NOT RUN here |
| VRAM before to after | 7 to 925 MiB | 7 to 933 MiB |
| RAM available before to after | 23010893824 to 22664998912 bytes | 23322943488 to 22957260800 bytes |

Per-kind correctness: LlamaRack classification 0/6, formatting 3/3,
structured extraction 3/6, summarization 3/6, text transformation 3/3.
Ollama classification 6/6, formatting 3/3, structured extraction 6/6,
summarization 3/6, text transformation 0/3. Artifacts differ, instruct
versus thinking, so correctness is not a pure runtime verdict. The
expanded strict checks supersede the earlier 24/24 and 21/24 quality
claim for decision purposes. Decision remains adjust and keep evaluating,
Ollama fallback retained, cloud preserved. Akho Stage 6 live proof, not
this endpoint hook, proves interactive scheduler priority. The interactive overlap hook measures endpoint behavior only and
records whether the background stream was active;
Akho scheduler priority remains backend Stage 6 proof, because Akho owns
dispatch, scheduling, persistence, cancellation and result acceptance.

Exact live commands after unloading the Instance for a cold first case and
starting isolated loopback services:

```sh
BENCHMARK_API_KEY="$LLAMARACK_INFERENCE_KEY" python3 benchmark/run.py \
  --base-url http://127.0.0.1:18888/v1 --model lfm2-5-gtx \
  --label llamarack-gtx --repeats 3 --concurrency 1 --cold-first \
  --context-tokens 3500 --out /tmp/llamarack-benchmark.json \
  --csv-out /tmp/llamarack-benchmark.csv

BENCHMARK_API_KEY=ollama python3 benchmark/run.py \
  --base-url http://127.0.0.1:11434/v1 --model lfm2.5-thinking:latest \
  --label ollama-gtx --repeats 3 --concurrency 1 --cold-first \
  --context-tokens 3500 --out /tmp/ollama-benchmark.json \
  --csv-out /tmp/ollama-benchmark.csv
```

Resource-pressure eviction remains NOT RUN with issue 3 open. Decision
unchanged: adjust and keep evaluating, Ollama fallback retained, cloud
providers preserved, no migration or Ollama retirement claim.
