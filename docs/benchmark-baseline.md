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

## Model quality acceptance criteria, current gate 2027-01-01

These criteria are the current acceptance gate for bounded delegated tasks.
They are generic: no model, machine, or provider name is a product default,
and acceptance applies only to the exact artifact, runtime, context,
concurrency, and task kinds tested. Any change to artifact identity,
quantization, chat template, runtime version, configured context, or prompt
set version requires requalification. The expanded strict benchmark result
in docs/benchmark-report.md is classified against this gate there.

Evidence required for every qualification run:

- Artifact identity: artifact name and hash, quantization, trained and
  configured context, runtime name and version or image digest, generation
  parameters, host and GPU discovered live, and cold or warm state. Missing
  or mismatched identity makes the run invalid evidence, result NOT RUN.
  The harness enforces this: qualification is the default mode and
  --artifact-sha256 is mandatory there, validated as 64 lowercase hex
  characters before any benchmark request runs. Runs without artifact
  identity must use --mode exploratory; their reports are labeled
  exploratory with qualification_evidence false and are not qualification
  evidence.
- Prompt set: versioned prompt set with hashes, checkable expected answers,
  no secrets or private workspace content, at least 3 repeats per prompt at
  recorded generation parameters. Fewer repeats is NOT RUN, not a pass.
- Correctness: overall correctness at least 80 percent and per-kind
  correctness at least 80 percent for every kind claimed. A kind below
  80 percent is rejected for that kind, a zero per-kind result is never
  hidden by the overall score, and unclaimed kinds are not accepted.
- Structured output: for structured kinds, every response must be
  schema-valid (exact keys and typed values where the schema requires them)
  and correctness must meet the per-kind threshold. A separate validity
  rate must be recorded; correctness alone does not prove validity rate.
- Exact instruction adherence: exact-text, exact-format, and fixed-label
  prompts must pass every repeat. One deviation rejects that prompt kind
  until requalified.
- Repeatability: a prompt is repeatable only when every repeat passes
  correctness and format checks. Report repeatable prompts per kind; a
  kind with any non-repeatable prompt cannot be claimed above its measured
  per-kind rate.
- Context probe: a varied-content needle probe near the configured context,
  with the reserve for output stated before the run, must retrieve the exact
  marker buried in distinct records, not merely serve the tokens. Repetitive
  single-word filler is not a valid probe. Serving tokens with a wrong answer
  is FAIL for long-context delegated tasks at that context. The probe seed is
  recorded with --context-seed, the prompt sha256 is recorded, needle position
  and record values vary with the seed, and PASS additionally requires the
  provider-reported prompt_tokens to be within 85 to 115 percent of the
  target. Retrieval with missing or out-of-band prompt_tokens is NOT RUN,
  because retrieval at the target context is not proven.
- Streaming: first non-empty content delta, content and empty chunk counts,
  malformed event count, and a terminal done marker are recorded. Missing
  terminal marker or malformed events is FAIL.
- Cancellation: client cancellation, recovery correctness on the next
  request, and server-side stop are three separate results. Recovery with a
  wrong answer is FAIL; server-side stop without direct evidence is
  NOT RUN. Both must PASS for unattended delegation. Server-side stop is
  PASS only with --cancellation-evidence, a JSON object or journal whose
  request_id matches the cancelled request identity from the endpoint
  response headers, with a client cancellation stop_reason, zero
  tokens_generated_after_stop, and completed_normally false. Evidence
  that cannot be correlated to the cancelled request is NOT RUN, and
  mismatched or completed evidence is FAIL. A local server fixture test
  proves the harness detects a real disconnect, it is not live model
  server proof.
- Error probes: bad model and bad auth must return the expected client
  error class, redirects must not be followed with credentials, and a 3xx
  or 5xx answer to an error probe is FAIL.
- Latency and resources: cold load, warm median, p95 and maximum latency,
  time to first content, token rates from provider counters where available
  (wall-clock rates labeled estimates), and RAM and per-device VRAM before,
  during, and after are recorded, with no out-of-memory event. Latency
  acceptance additionally requires a predeclared budget declared before the run for
  that deployment. The harness fails closed: qualification mode requires
  --warm-p95-latency-budget-seconds, validated as a finite positive number
  before any request, or a declared latency budget config file through
  --latency-budget-config carrying warm_p95_latency_budget_seconds and
  declared_for, the deployment the budget was declared for. A flag and a
  config that disagree, an unknown config key, or an undeclared budget in
  qualification mode fails closed before any request. The report records
  the budget source, declared_for, and config sha256, and gates observed
  warm p95 against it as PASS or FAIL. Exploratory runs without a budget record latency acceptance
  as NOT RUN. No universal latency number is hardcoded here. Latency evidence
  needs at least 3 warm samples with consistent median, p95 and max; invalid
  or thin samples never PASS.
- Failure classification: every failed row carries a structured
  failure_class, one of correctness, format, context, cancellation,
  timeout, resource, or harness, in both the JSON report rows and the CSV
  export, with per-class counts in the summary. Passed rows carry a null
  failure_class. An unclassified failure makes the evidence incomplete,
  result FAIL for gate completeness.
- Artifact comparison: different artifacts, for example instruct versus
  thinking variants of one family, must not be presented as a pure runtime
  verdict. State every artifact difference next to the comparison.

- Interactive scheduling priority: the endpoint overlap hook does not prove
  Akho scheduler priority, and backend overlap alone does not either.
  Scheduler priority is PASS only with backend journal evidence supplied
  through --scheduler-priority-evidence as a JSON object, a JSON event
  list, or JSONL journal events (enqueued, admitted, completed, preempted,
  resumed, scheduler_decision, each with role, request_id, priority, and a
  numeric or timezone-aware timestamp), carrying distinct backend run and
  request identity, background and interactive priorities, enqueue, admission
  and completion order, and the scheduler decision, and showing either a
  queue jump (background enqueued first, interactive admitted before the
  queued background) or preemption (background admitted, then preempted for
  interactive, then resumed after interactive completion). Without that
  backend evidence the gate is NOT RUN and the missing fields are named in
  the report. Incomplete, overlap-only, or out-of-order evidence is FAIL.
  Conflicting journal identities, priorities, or duplicate timestamps fail
  closed at ingestion, and the report records the evidence sha256. Quality
  gate counts must be internally consistent: per-kind passed, total, rate,
  and failure class counts, and overall counts equal to the per-kind sums,
  or the gate is FAIL.

Acceptance rule: a model is accepted for unattended bounded delegation only
for kinds meeting every threshold above, and only when streaming,
cancellation recovery, server-side stop, and error probes all PASS.
Per-kind quality passes with a failed operational probe are supervised-trial
evidence only, not acceptance. Overall score alone never accepts a model.
Every report carries gates.evidence_matrix with PASS, FAIL, or NOT RUN per
gate (artifact identity, prompt repeats, quality per kind, varied context
probe, streaming, cancellation recovery, server-side stop, error probes,
latency budget, scheduler priority) plus acceptance_status and
accepted_for_unattended_delegation. Qualification mode alone is not
acceptance: skipped probes, fewer than 3 repeats, missing scheduler evidence,
or missing server-side stop evidence keep acceptance NOT RUN.
