#!/usr/bin/env python3
# Benchmark an OpenAI-compatible endpoint against benchmark/prompts.json.
# Live endpoint required for live results. Records cold and warm latency,
# streaming TTFT, wall-clock token rates from provider usage, context,
# cancellation, errors, concurrency queueing, an interactive overlap hook,
# correctness, repeats with statistics, and host resources when available.
import argparse, concurrent.futures, csv, datetime, hashlib, ipaddress, json, math, os, pathlib, re, statistics
import subprocess, threading, time, urllib.error, urllib.parse, urllib.request

def validate_base_url(base_url):
    parsed = urllib.parse.urlsplit(base_url)
    host = parsed.hostname
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base URL must be a private HTTP(S) URL without credentials, query, or fragment")
    if host == "localhost" or ("." not in host and re.fullmatch(r"[A-Za-z0-9_-]+", host)):
        return base_url.rstrip("/")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("base URL host must be loopback, private, link-local, localhost, or a single-label service name")
    if not (address.is_loopback or address.is_private or address.is_link_local):
        raise ValueError("base URL host must be loopback, private, or link-local; API keys are never sent to public hosts")
    return base_url.rstrip("/")

def file_sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()

def validate_artifact_sha256(value, required=False):
    if value is None:
        if required:
            raise ValueError("--artifact-sha256 is required for qualification runs; "
                             "use --mode exploratory for runs without artifact identity")
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("artifact sha256 must be 64 lowercase hex characters")
    return value

FAILURE_CLASSES = ("correctness", "format", "context", "cancellation",
                   "timeout", "resource", "harness")

def classify_failure(case=None, error=None):
    kind = case.get("kind", "") if isinstance(case, dict) else str(case or "")
    if error is not None:
        text = str(error).lower()
        code = getattr(error, "code", None)
        if isinstance(error, (TimeoutError,)) or "timed out" in text or "timeout" in text or code in (408, 504):
            return "timeout"
        if "cancel" in text or type(error).__name__ == "CancelledError":
            return "cancellation"
        if code == 413 or "context length" in text or "context window" in text or "too many tokens" in text or "prompt is too long" in text:
            return "context"
        if code in (429, 503, 507) or "out of memory" in text or "cuda" in text and "memory" in text or "resource" in text and "exhaust" in text:
            return "resource"
        if isinstance(error, (ValueError, json.JSONDecodeError)) or "malformed" in text or "no string message content" in text:
            return "format"
        return "harness"
    if isinstance(case, dict) and (case.get("expect_json_keys") or case.get("expect_json_values")
                                   or case.get("expect_json_array") is not None):
        return "format"
    if kind in ("formatting", "structured-extraction", "structured", "format"):
        return "format"
    if kind in ("context", "long-context"):
        return "context"
    if kind in ("cancellation", "cancel"):
        return "cancellation"
    return "correctness"

def validate_latency_budget(value, required=False):
    if value is None:
        if required:
            raise ValueError("--warm-p95-latency-budget-seconds is required for qualification runs; "
                             "declare the deployment latency budget before the run or use --mode exploratory")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 3600:
        raise ValueError("warm p95 latency budget must be a finite number of seconds between 0 and 3600")
    return float(value)

LATENCY_BUDGET_CONFIG_KEYS = {"warm_p95_latency_budget_seconds", "declared_for", "note"}

def load_latency_budget_config(path):
    try:
        raw = pathlib.Path(path).read_bytes()
    except OSError as error:
        raise ValueError(f"latency budget config cannot be read: {path}") from error
    try:
        data = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("latency budget config must be a JSON object") from error
    if not isinstance(data, dict):
        raise ValueError("latency budget config must be a JSON object")
    unknown = sorted(set(data) - LATENCY_BUDGET_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"latency budget config has unknown keys: {', '.join(unknown)}")
    if "warm_p95_latency_budget_seconds" not in data:
        raise ValueError("latency budget config must declare warm_p95_latency_budget_seconds before the run")
    declared_for = data.get("declared_for")
    if not isinstance(declared_for, str) or not declared_for.strip():
        raise ValueError("latency budget config must name declared_for, the deployment the budget was declared for")
    note = data.get("note")
    if note is not None and not isinstance(note, str):
        raise ValueError("latency budget config note must be a string")
    return {"warm_p95_latency_budget_seconds": validate_latency_budget(
                data["warm_p95_latency_budget_seconds"], required=True),
            "declared_for": declared_for.strip(), "note": note,
            "config_sha256": hashlib.sha256(raw).hexdigest()}

def resolve_latency_budget(cli_value, config_path=None, required=False):
    cli_budget = validate_latency_budget(cli_value)
    config = load_latency_budget_config(config_path) if config_path else None
    if cli_budget is not None and config and cli_budget != config["warm_p95_latency_budget_seconds"]:
        raise ValueError("latency budget flag and config disagree; declare one budget before the run")
    value = cli_budget if cli_budget is not None else config["warm_p95_latency_budget_seconds"] if config else None
    if value is None and required:
        validate_latency_budget(None, required=True)
    source = "cli+config" if cli_budget is not None and config else "cli" if cli_budget is not None else "config" if config else None
    return value, {"source": source,
                   "declared_for": config["declared_for"] if config else None,
                   "config_sha256": config["config_sha256"] if config else None}

def validate_args(args):
    ranges = (("repeats", args.repeats, 1, 100), ("concurrency", args.concurrency, 1, 32),
              ("max_tokens", args.max_tokens, 1, 32768), ("temperature", args.temperature, 0, 2),
              ("timeout", args.timeout, 0.001, 3600))
    for name, value, low, high in ranges:
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
    if args.context_tokens != 0 and not 128 <= args.context_tokens <= 1048576:
        raise ValueError("context_tokens must be 0 or between 128 and 1048576")
    mode = getattr(args, "mode", "qualification")
    if mode not in ("qualification", "exploratory"):
        raise ValueError("mode must be qualification or exploratory")
    validate_artifact_sha256(getattr(args, "artifact_sha256", None),
                             required=(mode == "qualification"))
    resolve_latency_budget(getattr(args, "warm_p95_latency_budget_seconds", None),
                           getattr(args, "latency_budget_config", None),
                           required=(mode == "qualification"))
    seed = getattr(args, "context_seed", None)
    if seed is not None and (not str(seed).strip() or len(str(seed)) > 128 or "\n" in str(seed)):
        raise ValueError("context seed must be 1 to 128 characters on one line")
    validate_base_url(args.base_url)

def payload(model, prompt, stream, max_tokens, temperature):
    return json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "temperature": temperature, "stream": stream}).encode()

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

OPENER = urllib.request.build_opener(NoRedirect)

def open_no_redirect(req, timeout):
    # Redirects are never followed, so Authorization cannot cross origin,
    # host, or a scheme downgrade. A 3xx is reported as an error probe result.
    return OPENER.open(req, timeout=timeout)

def content_delta(event):
    choices = event.get("choices") if isinstance(event, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    delta = choices[0].get("delta")
    content = delta.get("content") if isinstance(delta, dict) else None
    return content if isinstance(content, str) else ""

def make_request(base_url, model, api_key, prompt, stream=False, max_tokens=1024, temperature=0):
    return urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
        data=payload(model, prompt, stream, max_tokens, temperature),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})

def rates(usage, seconds):
    if not seconds:
        return {}
    out = {}
    for source, target in (("prompt_tokens", "prompt_tokens_per_second_wall"),
                           ("completion_tokens", "decode_tokens_per_second_wall"),
                           ("total_tokens", "total_tokens_per_second_wall")):
        if isinstance(usage.get(source), (int, float)):
            out[target] = round(usage[source] / seconds, 3)
    return out

def call(base_url, model, api_key, prompt, timeout=180, max_tokens=1024, temperature=0):
    start = time.perf_counter()
    req = make_request(base_url, model, api_key, prompt, False, max_tokens, temperature)
    with open_no_redirect(req, timeout) as resp:
        data = json.loads(resp.read().decode())
    seconds = time.perf_counter() - start
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError("endpoint returned an error payload with HTTP success")
    choices = data.get("choices")
    message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str):
        raise ValueError("endpoint response has no string message content")
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    return {"text": text, "seconds": round(seconds, 3),
            "usage": usage, **rates(usage, seconds)}

def stream_probe(base_url, model, api_key, prompt, timeout=180, max_tokens=1024, temperature=0):
    start = time.perf_counter(); ttft = None; events = 0; content_chunks = 0
    empty_chunks = 0; malformed_events = 0; error_events = 0; chars = 0; usage = {}; done = False
    req = make_request(base_url, model, api_key, prompt, True, max_tokens, temperature)
    with open_no_redirect(req, timeout) as resp:
        for raw in resp:
            line = raw.decode(errors="ignore").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True; continue
            events += 1
            try:
                event = json.loads(data)
            except Exception:
                malformed_events += 1; continue
            if not isinstance(event, dict) or event.get("error"):
                error_events += 1; continue
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            content = content_delta(event)
            if not content:
                empty_chunks += 1; continue
            content_chunks += 1; chars += len(content)
            if ttft is None:
                ttft = time.perf_counter() - start
    seconds = time.perf_counter() - start
    ok = done and ttft is not None and chars > 0 and error_events == 0 and malformed_events == 0
    return {"ok": ok, "failure_class": None if ok else "format", "ttft_seconds": round(ttft, 3) if ttft is not None else None,
            "ttft_definition": "first non-empty content delta, excluding headers, role and empty chunks",
            "total_seconds": round(seconds, 3), "chunks": content_chunks,
            "content_chunks": content_chunks, "empty_chunks": empty_chunks, "events": events,
            "malformed_events": malformed_events, "error_events": error_events, "done": done,
            "output_chars": chars, "usage": usage, **rates(usage, seconds)}

def cancel_probe(base_url, model, api_key, timeout=180, temperature=0):
    prompt = "Count slowly from 1 to 500, one number per line."
    req = make_request(base_url, model, api_key, prompt, True, 1024, temperature)
    start = time.perf_counter(); content_chunks = 0; empty_chunks = 0; first_content = None
    resp = open_no_redirect(req, timeout)
    server_request_id = None
    headers = getattr(resp, "headers", None)
    if headers is not None:
        for name in ("x-request-id", "x-correlation-id", "request-id"):
            value = headers.get(name)
            if isinstance(value, str) and value.strip():
                server_request_id = value.strip(); break
    try:
        for raw in resp:
            line = raw.decode(errors="ignore").strip()
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            try:
                event = json.loads(line[5:].strip())
            except Exception:
                continue
            if not content_delta(event):
                empty_chunks += 1; continue
            content_chunks += 1
            if first_content is None:
                first_content = time.perf_counter()
            if content_chunks >= 3:
                break
    finally:
        cancel_requested = time.perf_counter(); resp.close(); close_done = time.perf_counter()
    stream_closed = bool(getattr(resp, "closed", False))
    recovery_started = time.perf_counter()
    recovery = call(base_url, model, api_key, "Reply exactly: alive", timeout, 32, temperature)
    recovery_ok = recovery["text"].strip().lower() == "alive"
    ok = content_chunks >= 3 and stream_closed and recovery_ok
    return {"ok": ok, "failure_class": None if ok else "cancellation", "content_chunks_before_cancel": content_chunks,
            "chunks_before_cancel": content_chunks, "empty_chunks_before_cancel": empty_chunks,
            "first_content_seconds": round(first_content - start, 3) if first_content else None,
            "cancel_requested_after_seconds": round(cancel_requested - start, 3),
            "cancel_after_seconds": round(cancel_requested - start, 3),
            "client_close_seconds": round(close_done - cancel_requested, 3),
            "client_stream_closed": stream_closed, "server_stop_verified": False,
            "server_stop_status": "NOT RUN", "server_request_id": server_request_id,
            "server_stop_reason": "no correlated server-side stop evidence supplied",
            "note": "client stream closure and recovery are measured; server-side stop needs correlated server evidence",
            "recovery_started_after_cancel_seconds": round(recovery_started - cancel_requested, 3),
            "recovery_seconds": recovery["seconds"], "recovery_ok": recovery_ok}

def context_prompt(target_tokens, seed=None):
    if not isinstance(target_tokens, int) or isinstance(target_tokens, bool) or target_tokens < 128:
        raise ValueError("context probe target must be an integer of at least 128 tokens")
    seed_text = f"akho-context-{target_tokens}" if seed is None else str(seed)
    if not seed_text.strip() or len(seed_text) > 128 or "\n" in seed_text:
        raise ValueError("context probe seed must be 1 to 128 characters on one line")
    digest = hashlib.sha256(seed_text.encode()).hexdigest()
    seed_offset = int(digest[:8], 16)
    needle_fraction = 0.25 + (int(digest[10:14], 16) % 61) / 100
    subjects = ("harbor crane", "archive shelf", "cooling pump", "signal relay", "storage array",
                "weather station", "rail switch", "water gauge", "power cabinet", "optical bench",
                "sorting belt", "vacuum chamber", "garden sensor", "bridge camera", "freight dock")
    actions = ("reported", "measured", "recorded", "checked", "sampled", "logged", "verified",
               "counted", "weighed", "timed", "inspected", "calibrated")
    units = ("kilograms", "seconds", "litres", "watts", "metres", "packets", "samples", "cycles")
    states = ("steady", "rising", "falling", "stable", "variable", "nominal", "quiet", "active")
    needle = "needle-" + digest[:10]
    lines = []
    words = 0
    index = 0
    needle_at = None
    budget_words = max(64, target_tokens - 28)
    while words < budget_words:
        if needle_at is None and words >= budget_words * needle_fraction:
            line = f"record {index:05d} special marker code {needle} stored in vault {index % 97} for later retrieval"
            needle_at = len(lines)
        else:
            subject = subjects[(index * 7 + index // 11 + seed_offset) % len(subjects)]
            action = actions[(index * 5 + index // 13 + seed_offset // 7) % len(actions)]
            unit = units[(index * 3 + index // 7 + seed_offset // 13) % len(units)]
            state = states[(index * 11 + index // 17 + seed_offset // 29) % len(states)]
            value = (index * 7919 + 104729 + seed_offset) % 100000
            line = (f"record {index:05d} sector {index % 89} {subject} {action} {value} {unit} "
                    f"during interval {index % 1440} with status {state} and checksum {(index * 31 + 17) % 9973}")
        lines.append(line)
        words += len(line.split())
        index += 1
    prompt = "\n".join(lines) + "\nFind the special marker code in the records above. Reply with that code exactly and nothing else."
    return prompt, needle, {"probe_kind": "varied-content-needle", "seed": seed_text,
                            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                            "prompt_words": len(prompt.split()),
                            "record_count": len(lines),
                            "unique_record_ratio": round(len(set(lines)) / len(lines), 3),
                            "needle_record_ratio": round(needle_at / max(1, len(lines) - 1), 3)}

def context_probe(base_url, model, api_key, target_tokens, timeout=180, temperature=0, seed=None):
    if target_tokens <= 0:
        return {"skipped": True, "ok": False, "status": "NOT RUN",
                "reason": "context target disabled"}
    prompt, needle, meta = context_prompt(target_tokens, seed=seed)
    result = call(base_url, model, api_key, prompt, timeout, 32, temperature)
    retrieval_ok = result["text"].strip() == needle
    prompt_tokens = (result.get("usage") or {}).get("prompt_tokens")
    token_count_valid = (isinstance(prompt_tokens, int)
                         and not isinstance(prompt_tokens, bool) and prompt_tokens > 0)
    in_band = token_count_valid and 0.85 * target_tokens <= prompt_tokens <= 1.15 * target_tokens
    if not retrieval_ok:
        status, reason = "FAIL", "exact marker was not retrieved"
    elif not in_band:
        status = "NOT RUN"
        reason = ("provider prompt_tokens missing or outside 85 to 115 percent of target; "
                  "retrieval at the target context is not proven")
    else:
        status, reason = "PASS", "exact marker retrieved at provider-reported target token count"
    return {"target_tokens": target_tokens, "seconds": result["seconds"], "usage": result["usage"],
            "prompt_tokens": prompt_tokens if token_count_valid else None,
            "retrieval_ok": retrieval_ok, "ok": status == "PASS", "status": status,
            "reason": reason,
            "failure_class": None if status == "PASS" else "context", **meta,
            **{k: v for k, v in result.items() if k.endswith("_wall")}}

def expected_error_ok(name, status):
    return status in ((400, 404, 422) if name == "bad_model" else (401, 403))

def error_probe(base_url, model, api_key, timeout=180):
    probes = {}
    for name, probe_model, key in (("bad_model", "no-such-model-benchmark", api_key),
                                   ("bad_auth", model, "invalid-benchmark-key")):
        try:
            call(base_url, probe_model, key, "hi", timeout, 8, 0)
            probes[name] = {"error_expected": True, "got": "success", "ok": False}
        except urllib.error.HTTPError as error:
            probes[name] = {"error_expected": True, "http_status": error.code,
                            "ok": expected_error_ok(name, error.code),
                            "note": "only the expected client-error class passes; 3xx and 5xx fail"}
        except Exception as error:
            probes[name] = {"error_expected": True, "error": str(error)[:200], "ok": False}
    ok = all(probe["ok"] for probe in probes.values())
    return {"ok": ok, "failure_class": None if ok else "harness", **probes}

def concurrency_probe(base_url, model, api_key, cases, parallel, timeout=180, max_tokens=1024, temperature=0):
    if not cases or not 1 <= parallel <= 32:
        raise ValueError("concurrency probe requires cases and parallel between 1 and 32")
    selected = [cases[i % len(cases)] for i in range(parallel)]
    barrier = threading.Barrier(len(selected)); origin = time.perf_counter()
    def one(case):
        barrier.wait(timeout=10); started = time.perf_counter()
        try:
            result = call(base_url, model, api_key, case["prompt"], timeout, max_tokens, temperature)
            ok = check(case, result["text"])
            return {"case": case["id"], "start_offset_seconds": round(started - origin, 3),
                    "seconds": result["seconds"], "ok": ok,
                    "failure_class": None if ok else classify_failure(case)}
        except Exception as error:
            return {"case": case["id"], "start_offset_seconds": round(started - origin, 3),
                    "seconds": round(time.perf_counter() - started, 3), "ok": False,
                    "failure_class": classify_failure(case, error),
                    "error": str(error)[:200]}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(selected)) as pool:
        rows = list(pool.map(one, selected))
    return {"ok": all(row["ok"] for row in rows), "passed": sum(row["ok"] for row in rows),
            "failed": sum(not row["ok"] for row in rows),
            "parallel": len(selected), "wall_seconds": round(time.perf_counter() - origin, 3),
            "rows": rows, "note": "one client request; no queue or scheduler admission is measured" if parallel == 1 else "simultaneous client requests; endpoint may serialize them, scheduler admission is not measured"}

def priority_probe(base_url, model, api_key, timeout=180, temperature=0):
    active = threading.Event(); done = threading.Event(); result = {}
    def background():
        started = time.perf_counter(); chunks = 0
        try:
            req = make_request(base_url, model, api_key,
                "Write a detailed numbered list from 1 to 200.", True, 1024, temperature)
            with open_no_redirect(req, timeout) as resp:
                for raw in resp:
                    line = raw.decode(errors="ignore").strip()
                    if not line.startswith("data:") or "[DONE]" in line:
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    if not content_delta(event):
                        continue
                    chunks += 1
                    if chunks == 1:
                        result["background_first_chunk_seconds"] = round(time.perf_counter() - started, 3)
                        result["background_first_content_seconds"] = result["background_first_chunk_seconds"]
                        active.set()
            result.update({"background_seconds": round(time.perf_counter() - started, 3),
                           "background_chunks": chunks})
        except Exception as error:
            result["background_error"] = str(error)[:200]
        finally:
            active.set(); done.set()
    thread = threading.Thread(target=background, daemon=True); started = time.perf_counter(); thread.start()
    if not active.wait(timeout=min(timeout, 30)) or "background_first_chunk_seconds" not in result:
        return {"ok": False, "background_active_before_interactive": False,
                "proves_scheduler_priority": False,
                "note": "background stream did not produce first content; overlap not proven",
                "background_error": result.get("background_error")}
    interactive_started = time.perf_counter()
    interactive = call(base_url, model, api_key, "Reply exactly: interactive", timeout, 32, temperature)
    interactive_done = time.perf_counter()
    background_was_active = not done.is_set()
    thread.join(timeout)
    return {"ok": interactive["text"].strip().lower() == "interactive" and background_was_active,
            "background_active_before_interactive": True,
            "background_active_when_interactive_completed": background_was_active,
            "background_first_chunk_seconds": result.get("background_first_chunk_seconds"),
            "interactive_seconds": interactive["seconds"],
            "interactive_ok": interactive["text"].strip().lower() == "interactive",
            "background_seconds": result.get("background_seconds"),
            "background_chunks": result.get("background_chunks"),
            "wall_seconds": round(time.perf_counter() - started, 3),
            "proves_scheduler_priority": False,
            "note": "endpoint overlap hook only; active background stream proven by first content chunk, Akho scheduler priority is backend Stage 6 proof"}

def resource_snapshot():
    snap = {}
    try:
        info = {}
        for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1); info[key] = int(value.strip().split()[0]) * 1024
        snap["ram_total_bytes"] = info.get("MemTotal"); snap["ram_available_bytes"] = info.get("MemAvailable")
    except Exception:
        pass
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            name, used, total, util = [part.strip() for part in out.stdout.strip().splitlines()[0].split(",")]
            snap["gpu"] = {"name": name, "vram_used_mib": int(used), "vram_total_mib": int(total),
                           "utilization_percent": int(util)}
    except Exception:
        pass
    return snap

def parse_json_text(text):
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I)
    return json.loads(cleaned)

def check(case, text):
    stripped = text.strip()
    if not stripped:
        return False
    if case.get("expect_exact") is not None and stripped != case["expect_exact"]:
        return False
    if case.get("expect_exact_ci") is not None and stripped.lower() != case["expect_exact_ci"].lower():
        return False
    for needle in case.get("expect_contains", []):
        pattern = r"(?<![A-Za-z0-9])" + re.escape(needle) + r"(?![A-Za-z0-9])"
        if not re.search(pattern, text, re.I):
            return False
    if case.get("expect_regex") and not re.search(case["expect_regex"], text, re.I | re.S):
        return False
    if case.get("expect_json_keys") or case.get("expect_json_values") or case.get("expect_json_array") is not None:
        try:
            parsed = parse_json_text(text)
        except Exception:
            return False
        if case.get("expect_json_keys"):
            if not isinstance(parsed, dict) or set(parsed) != set(case["expect_json_keys"]):
                return False
        if case.get("expect_json_values"):
            if not isinstance(parsed, dict) or set(parsed) != set(case["expect_json_values"]):
                return False
            if any(parsed.get(k) != v or type(parsed.get(k)) is not type(v)
                   for k, v in case["expect_json_values"].items()):
                return False
        if case.get("expect_json_array") is not None:
            if not isinstance(parsed, list) or parsed != case["expect_json_array"]:
                return False
            if any(type(a) is not type(b) for a, b in zip(parsed, case["expect_json_array"])):
                return False
    return True

def stats(values):
    clean = [float(v) for v in values if isinstance(v, (int, float))
             and not isinstance(v, bool) and math.isfinite(v) and v >= 0]
    if not clean:
        return {"count": 0}
    ordered = sorted(clean)
    p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
    return {"count": len(clean), "min": round(min(clean), 3), "mean": round(statistics.mean(clean), 3),
            "median": round(statistics.median(clean), 3), "p95": round(p95, 3),
            "max": round(max(clean), 3),
            "stdev": round(statistics.stdev(clean), 3) if len(clean) > 1 else 0.0}

def summarize(rows):
    def group(selected):
        ok = [row for row in selected if row.get("ok")]
        failed = [row for row in selected if not row.get("ok")]
        classes = {}
        for row in failed:
            name = row.get("failure_class") or classify_failure(
                {"kind": row.get("kind", "")}, row.get("error"))
            classes[name] = classes.get(name, 0) + 1
        return {"passed": len(ok), "failed": len(failed), "total": len(selected),
                "failure_classes": classes,
                "success_rate": round(len(ok) / len(selected), 3) if selected else None,
                "seconds": stats([row.get("seconds") for row in selected]),
                "passed_seconds": stats([row.get("seconds") for row in ok]),
                "failed_seconds": stats([row.get("seconds") for row in failed]),
                "decode_tokens_per_second_wall": stats(
                    [row.get("decode_tokens_per_second_wall") for row in selected]),
                "prompt_tokens_per_second_wall": stats(
                    [row.get("prompt_tokens_per_second_wall") for row in selected])}
    kinds = sorted({row["kind"] for row in rows})
    cold = [row for row in rows if row.get("phase") == "cold"]
    warm = [row for row in rows if row.get("phase") == "warm"]
    return {"overall": group(rows), "cold_first": group(cold),
            "cold_first_caller_asserted": bool(cold),
            "cold_first_verified": False,
            "cold_first_note": "cold phase is caller asserted after unload; harness cannot verify model was unloaded",
            "warm": group(warm),
            "by_kind": {kind: group([row for row in rows if row["kind"] == kind]) for kind in kinds}}

def quality_gate(summary, threshold=0.8):
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or not 0 < threshold <= 1:
        raise ValueError("quality threshold must be a finite number between 0 and 1")
    by_kind = {}
    for kind, group in sorted((summary.get("by_kind") or {}).items()):
        rate = group.get("success_rate")
        total = group.get("total", 0)
        classes = group.get("failure_classes", {})
        valid = (isinstance(rate, (int, float)) and not isinstance(rate, bool)
                 and math.isfinite(rate) and 0 <= rate <= 1
                 and isinstance(total, int) and not isinstance(total, bool) and total > 0
                 and isinstance(group.get("passed", 0), int) and not isinstance(group.get("passed", 0), bool)
                 and 0 <= group.get("passed", 0) <= total
                 and abs(rate - group.get("passed", 0) / total) <= 0.0015
                 and isinstance(classes, dict)
                 and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in classes.values())
                 and sum(classes.values()) == total - group.get("passed", 0))
        passed = valid and rate >= threshold
        by_kind[kind] = {"status": "PASS" if passed else "FAIL", "success_rate": rate,
                         "passed": group.get("passed", 0), "total": group.get("total", 0),
                         "failure_classes": group.get("failure_classes", {})}
    overall = summary.get("overall") or {}
    overall_rate = overall.get("success_rate")
    kind_passed = sum(v["passed"] for v in by_kind.values() if isinstance(v["passed"], int) and not isinstance(v["passed"], bool))
    kind_total = sum(v["total"] for v in by_kind.values() if isinstance(v["total"], int) and not isinstance(v["total"], bool))
    overall_pass = (isinstance(overall_rate, (int, float))
                    and not isinstance(overall_rate, bool) and math.isfinite(overall_rate)
                    and threshold <= overall_rate <= 1
                    and overall.get("passed") == kind_passed
                    and overall.get("total") == kind_total and kind_total > 0
                    and abs(overall_rate - kind_passed / kind_total) <= 0.0015)
    return {"threshold": threshold,
            "status": "PASS" if overall_pass and by_kind and all(v["status"] == "PASS" for v in by_kind.values()) else "FAIL",
            "overall": {"status": "PASS" if overall_pass else "FAIL", "success_rate": overall_rate},
            "by_kind": by_kind,
            "accepted_kinds": [k for k, v in by_kind.items() if v["status"] == "PASS"],
            "rejected_kinds": [k for k, v in by_kind.items() if v["status"] != "PASS"],
            "note": "overall score never accepts a kind below threshold or with a zero result"}

def _valid_seconds(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)

def evaluate_latency_budget(summary, budget_seconds):
    budget = validate_latency_budget(budget_seconds)
    warm = (summary.get("warm") or {}).get("seconds") or {}
    observed = warm.get("p95")
    count = warm.get("count")
    if budget is None:
        return {"status": "NOT RUN", "budget_warm_p95_seconds": None,
                "observed_warm_p95_seconds": observed if _valid_seconds(observed) else None,
                "warm_sample_count": count if isinstance(count, int) else None,
                "reason": "no latency budget was declared before the run"}
    if not _valid_seconds(observed):
        return {"status": "NOT RUN", "budget_warm_p95_seconds": budget,
                "observed_warm_p95_seconds": None,
                "warm_sample_count": count if isinstance(count, int) else None,
                "reason": "no valid warm latency samples were recorded"}
    median, maximum = warm.get("median"), warm.get("max")
    if not isinstance(count, int) or isinstance(count, bool) or count < 3:
        return {"status": "NOT RUN", "budget_warm_p95_seconds": budget,
                "observed_warm_p95_seconds": observed,
                "warm_sample_count": count if isinstance(count, int) else None,
                "reason": "latency acceptance needs at least 3 warm samples"}
    if (not _valid_seconds(median) or not _valid_seconds(maximum)
            or not median <= observed <= maximum):
        return {"status": "FAIL", "budget_warm_p95_seconds": budget,
                "observed_warm_p95_seconds": observed,
                "observed_warm_median_seconds": median if _valid_seconds(median) else None,
                "observed_warm_max_seconds": maximum if _valid_seconds(maximum) else None,
                "warm_sample_count": count if isinstance(count, int) else None,
                "failure_class": "harness",
                "reason": "latency evidence needs at least 3 warm samples with consistent median, p95 and max"}
    passed = observed <= budget
    return {"status": "PASS" if passed else "FAIL", "budget_warm_p95_seconds": budget,
            "observed_warm_p95_seconds": observed,
            "observed_warm_median_seconds": median,
            "observed_warm_max_seconds": maximum,
            "warm_sample_count": count,
            "failure_class": None if passed else "timeout",
            "reason": "observed warm p95 within predeclared budget" if passed
                      else "observed warm p95 exceeds predeclared budget"}

SCHEDULER_EVIDENCE_FIELDS = ("backend_run_id", "background_request_id", "interactive_request_id",
    "background_priority", "interactive_priority", "background_enqueued_at",
    "background_admitted_at", "interactive_enqueued_at", "interactive_admitted_at",
    "background_completed_at", "interactive_completed_at", "scheduler_decision")

def verify_scheduler_priority_evidence(evidence):
    if evidence is None:
        return {"status": "NOT RUN", "proves_scheduler_priority": False, "pattern": None,
                "missing_backend_evidence": list(SCHEDULER_EVIDENCE_FIELDS),
                "reason": "endpoint overlap does not prove Akho backend scheduler priority; "
                          "backend journal evidence with request identity, priorities, enqueue, "
                          "admission, completion and scheduler decision is required"}
    if not isinstance(evidence, dict):
        return {"status": "FAIL", "proves_scheduler_priority": False, "pattern": None,
                "reason": "scheduler priority evidence must be a JSON object"}
    missing = [f for f in SCHEDULER_EVIDENCE_FIELDS
               if evidence.get(f) is None or evidence.get(f) == ""]
    if missing:
        return {"status": "FAIL", "proves_scheduler_priority": False, "pattern": None,
                "missing_backend_evidence": missing,
                "reason": "scheduler priority evidence is incomplete and fails closed"}
    ids = [evidence[f] for f in ("backend_run_id", "background_request_id", "interactive_request_id")]
    times = [evidence[f] for f in SCHEDULER_EVIDENCE_FIELDS if f.endswith("_at")]
    priorities = [evidence["background_priority"], evidence["interactive_priority"]]
    numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool)
                  and math.isfinite(v) and v >= 0 for v in times + priorities)
    pattern = None
    if numeric:
        bg_q, bg_a = evidence["background_enqueued_at"], evidence["background_admitted_at"]
        ui_q, ui_a = evidence["interactive_enqueued_at"], evidence["interactive_admitted_at"]
        bg_c, ui_c = evidence["background_completed_at"], evidence["interactive_completed_at"]
        if bg_q < ui_q <= ui_a < bg_a <= bg_c and ui_a <= ui_c:
            pattern = "queue_jump"
        else:
            preempted = evidence.get("background_preempted_at")
            resumed = evidence.get("background_resumed_at")
            if (bg_q <= bg_a < ui_q <= ui_a < bg_c and ui_a <= ui_c
                    and _valid_seconds(preempted) and _valid_seconds(resumed)
                    and bg_a < preempted <= ui_a and ui_c <= resumed < bg_c):
                pattern = "preemption"
    valid = (all(isinstance(v, str) and v.strip() for v in ids) and len(set(ids)) == 3
             and pattern is not None
             and evidence["interactive_priority"] > evidence["background_priority"]
             and isinstance(evidence["scheduler_decision"], str)
             and bool(evidence["scheduler_decision"].strip()))
    return {"status": "PASS" if valid else "FAIL", "proves_scheduler_priority": bool(valid),
            "pattern": pattern if valid else None,
            "backend_run_id": evidence["backend_run_id"],
            "reason": f"backend evidence shows {pattern} for interactive over background"
                      if valid else "backend evidence must show queue jump or preemption; "
                                    "overlap, identity, priority or timestamp order alone is invalid"}

def _evidence_timestamp(value):
    if _valid_seconds(value):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    return None

def derive_scheduler_evidence(events):
    if not isinstance(events, list) or not events:
        raise ValueError("scheduler journal must be a non-empty list of events")
    evidence, seen = {}, {}
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("scheduler journal events must be JSON objects")
        kind = str(event.get("event") or event.get("type") or "").strip().lower()
        run_id = event.get("backend_run_id") or event.get("run_id")
        if run_id is not None:
            if not isinstance(run_id, str) or not run_id.strip():
                raise ValueError("scheduler journal backend_run_id must be a non-empty string")
            if evidence.get("backend_run_id") not in (None, run_id.strip()):
                raise ValueError("scheduler journal mixes backend run identities")
            evidence["backend_run_id"] = run_id.strip()
        if kind in ("scheduler_decision", "decision"):
            decision = event.get("scheduler_decision") or event.get("decision") or event.get("reason")
            if not isinstance(decision, str) or not decision.strip():
                raise ValueError("scheduler journal decision event must carry the decision text")
            if evidence.get("scheduler_decision") not in (None, decision.strip()):
                raise ValueError("scheduler journal has conflicting scheduler decisions")
            evidence["scheduler_decision"] = decision.strip()
            continue
        if kind not in ("enqueued", "admitted", "completed", "preempted", "resumed"):
            raise ValueError(f"unknown scheduler journal event: {kind or 'missing'}")
        role = str(event.get("role") or event.get("priority_class") or "").strip().lower()
        if role not in ("background", "interactive"):
            raise ValueError("scheduler journal event role must be background or interactive")
        if kind in ("preempted", "resumed") and role != "background":
            raise ValueError("only the background request can be preempted or resumed")
        request_id = event.get("request_id")
        at = _evidence_timestamp(event.get("at", event.get("timestamp")))
        if not isinstance(request_id, str) or not request_id.strip() or at is None:
            raise ValueError("scheduler journal event needs request_id and a numeric or timezone-aware timestamp")
        request_id = request_id.strip()
        if evidence.get(f"{role}_request_id") not in (None, request_id):
            raise ValueError(f"scheduler journal mixes {role} request identities")
        evidence[f"{role}_request_id"] = request_id
        priority = event.get("priority")
        if priority is not None:
            if isinstance(priority, bool) or not isinstance(priority, (int, float)) or not math.isfinite(priority) or priority < 0:
                raise ValueError("scheduler journal priority must be a finite non-negative number")
            if evidence.get(f"{role}_priority") not in (None, priority):
                raise ValueError(f"scheduler journal has conflicting {role} priorities")
            evidence[f"{role}_priority"] = priority
        key = (role, kind)
        if key in seen and seen[key] != at:
            raise ValueError(f"scheduler journal has conflicting {role} {kind} timestamps")
        seen[key] = at
        evidence[f"{role}_{kind}_at"] = at
    return evidence

def _load_evidence_file(path):
    try:
        raw = pathlib.Path(path).read_bytes()
        text = raw.decode().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"evidence file cannot be read: {path}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        try:
            data = [json.loads(line) for line in text.splitlines() if line.strip()]
        except json.JSONDecodeError as error:
            raise ValueError("evidence file must be JSON, a JSON event list, or JSONL journal events") from error
        if not data:
            raise ValueError("evidence file is empty")
    return data, hashlib.sha256(raw).hexdigest()

def load_scheduler_evidence(path):
    data, sha256 = _load_evidence_file(path)
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        return derive_scheduler_evidence(data["events"]), sha256
    if isinstance(data, list):
        return derive_scheduler_evidence(data), sha256
    if isinstance(data, dict):
        evidence = dict(data)
        for field in list(evidence):
            if field.endswith("_at") and isinstance(evidence[field], str):
                parsed = _evidence_timestamp(evidence[field])
                if parsed is not None:
                    evidence[field] = parsed
        return evidence, sha256
    raise ValueError("scheduler evidence must be a JSON object or journal events")

SERVER_STOP_REASONS = {"client_disconnect", "client_cancelled", "client_canceled", "cancelled", "canceled"}

def verify_server_stop_evidence(evidence, server_request_id):
    if evidence is None:
        return {"status": "NOT RUN", "server_stop_verified": False,
                "reason": "no server-side stop evidence supplied; client close alone is not proof"}
    entries = evidence.get("events") if isinstance(evidence, dict) else evidence
    if isinstance(entries, list):
        stops = [e for e in entries if isinstance(e, dict) and ("stopped_at" in e or "stop_reason" in e)]
        if len(stops) != 1:
            return {"status": "FAIL", "server_stop_verified": False,
                    "reason": "server stop journal must contain exactly one stop entry"}
        evidence = stops[0]
    if not isinstance(evidence, dict):
        return {"status": "FAIL", "server_stop_verified": False,
                "reason": "server stop evidence must be a JSON object or journal"}
    if not isinstance(server_request_id, str) or not server_request_id.strip():
        return {"status": "NOT RUN", "server_stop_verified": False,
                "reason": "endpoint gave no request identity, so server stop evidence cannot be correlated"}
    stopped_at = _evidence_timestamp(evidence.get("stopped_at"))
    started_at = _evidence_timestamp(evidence.get("started_at")) if "started_at" in evidence else None
    tokens_after = evidence.get("tokens_generated_after_stop", evidence.get("generation_tokens_after_stop"))
    valid = (evidence.get("request_id") == server_request_id
             and stopped_at is not None
             and (started_at is None or started_at <= stopped_at)
             and str(evidence.get("stop_reason") or "").strip().lower() in SERVER_STOP_REASONS
             and isinstance(tokens_after, int) and not isinstance(tokens_after, bool)
             and tokens_after == 0
             and evidence.get("completed_normally") is False)
    return {"status": "PASS" if valid else "FAIL", "server_stop_verified": bool(valid),
            "request_id": evidence.get("request_id"), "stopped_at": stopped_at,
            "reason": "correlated server journal shows generation stopped after client cancellation with no tokens after stop"
                      if valid else "server stop evidence must match the cancelled request identity, name a client cancellation stop reason, show zero tokens generated after stop, and completed_normally false"}

def load_cancellation_evidence(path):
    data, sha256 = _load_evidence_file(path)
    if isinstance(data, (dict, list)):
        return data, sha256
    raise ValueError("cancellation evidence must be a JSON object or journal events")


def _probe_status(probe):
    if not isinstance(probe, dict) or probe.get("skipped"):
        return "NOT RUN"
    if probe.get("status") in ("PASS", "FAIL", "NOT RUN"):
        return probe["status"]
    if probe.get("ok") is True:
        return "PASS"
    if probe.get("ok") is False:
        return "FAIL"
    return "NOT RUN"

def build_evidence_matrix(mode, repeats, artifact_sha256, quality, latency, scheduler, probes):
    probes = probes or {}
    cancellation = probes.get("cancellation") or {}
    try:
        artifact_ok = bool(artifact_sha256 and validate_artifact_sha256(artifact_sha256))
    except ValueError:
        artifact_ok = False
    rows = [
        {"gate": "artifact_identity",
         "status": "PASS" if artifact_ok else "NOT RUN",
         "evidence": "exact artifact sha256 recorded" if artifact_ok else "no valid artifact sha256 recorded"},
        {"gate": "prompt_repeats",
         "status": "PASS" if isinstance(repeats, int) and repeats >= 3 else "NOT RUN",
         "evidence": f"{repeats} repeat(s) per prompt, at least 3 required"},
        {"gate": "quality_per_kind", "status": _probe_status(quality),
         "evidence": "overall and every claimed kind meet threshold; zero kind never hidden"},
        {"gate": "varied_context_probe", "status": _probe_status(probes.get("context")),
         "evidence": (probes.get("context") or {}).get("reason", "varied-content probe not run")},
        {"gate": "streaming", "status": _probe_status(probes.get("streaming")),
         "evidence": "streaming probe result"},
        {"gate": "cancellation_recovery", "status": _probe_status(cancellation),
         "evidence": "client cancellation and recovery result"},
        {"gate": "server_side_stop",
         "status": cancellation.get("server_stop_status") if cancellation.get("server_stop_status") in ("PASS", "FAIL", "NOT RUN")
                   else "PASS" if cancellation.get("server_stop_verified") is True else "NOT RUN",
         "evidence": cancellation.get("server_stop_reason") or "direct server-side stop evidence required, client close alone is not proof"},
        {"gate": "error_probes", "status": _probe_status(probes.get("errors")),
         "evidence": "bad model and bad auth expected client-error classes"},
        {"gate": "latency_budget", "status": _probe_status(latency),
         "evidence": (latency or {}).get("reason", "latency budget gate not run")},
        {"gate": "scheduler_priority", "status": _probe_status(scheduler),
         "evidence": (scheduler or {}).get("reason", "backend scheduler evidence not supplied")},
    ]
    accepted = mode == "qualification" and all(row["status"] == "PASS" for row in rows)
    status = "PASS" if accepted else "FAIL" if any(row["status"] == "FAIL" for row in rows) else "NOT RUN"
    return {"status": status, "accepted_for_unattended_delegation": accepted, "rows": rows,
            "note": "qualification mode alone is not acceptance; every row must PASS"}

def write_csv(path, rows):
    fields = ["case", "kind", "phase", "repeat", "ok", "failure_class", "seconds", "prompt_tokens", "completion_tokens",
              "prompt_tokens_per_second_wall", "decode_tokens_per_second_wall", "output_chars", "error"]
    with pathlib.Path(path).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields); writer.writeheader()
        for row in rows:
            usage = row.get("usage") or {}
            writer.writerow({field: usage.get(field, row.get(field, "")) for field in fields})

def guarded(name, fn):
    try:
        return fn()
    except Exception as error:
        failure_class = classify_failure(error=error)
        if failure_class == "harness":
            failure_class = {"context": "context", "cancellation": "cancellation",
                             "streaming": "format"}.get(name, "harness")
        return {"ok": False, "failure_class": failure_class,
                "error": str(error)[:300]}

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", required=True); p.add_argument("--model", required=True)
    p.add_argument("--label", required=True); p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--concurrency", type=int, default=1); p.add_argument("--out", required=True)
    p.add_argument("--csv-out"); p.add_argument("--prompts", default="benchmark/prompts.json")
    p.add_argument("--max-tokens", type=int, default=1024); p.add_argument("--temperature", type=float, default=0)
    p.add_argument("--timeout", type=float, default=180); p.add_argument("--context-tokens", type=int, default=3500)
    p.add_argument("--cold-first", action="store_true", help="label first case cold, caller unloads model first")
    p.add_argument("--skip-probes", action="store_true")
    p.add_argument("--artifact-sha256", help="sha256 of the exact model artifact under test, required for qualification")
    p.add_argument("--mode", choices=("qualification", "exploratory"), default="qualification",
                   help="qualification requires --artifact-sha256 and a predeclared latency budget; exploratory output is not qualification evidence")
    p.add_argument("--warm-p95-latency-budget-seconds", type=float,
                   help="deployment warm p95 latency budget declared before the run, required for qualification")
    p.add_argument("--context-seed", help="seed for varied context probe needle and record variation; recorded in report")
    p.add_argument("--scheduler-priority-evidence",
                   help="JSON object, event list, or JSONL Akho backend scheduler journal; absent means scheduler priority NOT RUN")
    p.add_argument("--latency-budget-config",
                   help="JSON config declaring warm_p95_latency_budget_seconds and declared_for before the run")
    p.add_argument("--cancellation-evidence",
                   help="JSON object or journal with correlated server-side stop evidence; absent means server stop NOT RUN")
    args = p.parse_args(); validate_args(args)
    budget, budget_provenance = resolve_latency_budget(
        args.warm_p95_latency_budget_seconds, args.latency_budget_config,
        required=(args.mode == "qualification"))
    args.warm_p95_latency_budget_seconds = budget
    scheduler_evidence, scheduler_evidence_sha256 = None, None
    if args.scheduler_priority_evidence:
        scheduler_evidence, scheduler_evidence_sha256 = load_scheduler_evidence(args.scheduler_priority_evidence)
    cancellation_evidence, cancellation_evidence_sha256 = None, None
    if args.cancellation_evidence:
        cancellation_evidence, cancellation_evidence_sha256 = load_cancellation_evidence(args.cancellation_evidence)
    api_key = os.environ.get("BENCHMARK_API_KEY", "")
    cases = json.loads(pathlib.Path(args.prompts).read_text())
    if not isinstance(cases, list) or not cases or any(
            not isinstance(case, dict) or not all(isinstance(case.get(k), str) and case[k]
            for k in ("id", "kind", "prompt")) for case in cases):
        raise ValueError("prompts must be a non-empty list with id, kind, and prompt strings")
    resources_before = resource_snapshot(); rows = []
    for case in cases:
        for repeat in range(args.repeats):
            phase = "cold" if args.cold_first and not rows else "warm"
            started = time.perf_counter()
            try:
                result = call(args.base_url, args.model, api_key, case["prompt"],
                              args.timeout, args.max_tokens, args.temperature)
                ok = check(case, result["text"])
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": ok, "failure_class": None if ok else classify_failure(case),
                             "seconds": result["seconds"],
                             "usage": result["usage"], "output_chars": len(result["text"]),
                             **{k: v for k, v in result.items() if k.endswith("_wall")}})
            except Exception as error:
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": False, "failure_class": classify_failure(case, error),
                             "seconds": round(time.perf_counter() - started, 3),
                             "error": str(error)[:300]})
    probes = {}
    if not args.skip_probes:
        probes["streaming"] = guarded("streaming", lambda: stream_probe(
            args.base_url, args.model, api_key, cases[0]["prompt"], args.timeout, args.max_tokens, args.temperature))
        probes["context"] = guarded("context", lambda: context_probe(
            args.base_url, args.model, api_key, args.context_tokens, args.timeout, args.temperature,
            seed=args.context_seed))
        probes["cancellation"] = guarded("cancellation", lambda: cancel_probe(
            args.base_url, args.model, api_key, args.timeout, args.temperature))
        probes["errors"] = guarded("errors", lambda: error_probe(
            args.base_url, args.model, api_key, args.timeout))
        probes["concurrency"] = guarded("concurrency", lambda: concurrency_probe(
            args.base_url, args.model, api_key, cases, args.concurrency, args.timeout,
            args.max_tokens, args.temperature))
        probes["interactive_priority_hook"] = guarded("priority", lambda: priority_probe(
            args.base_url, args.model, api_key, args.timeout, args.temperature))
    summary = summarize(rows)
    cancel_result = probes.get("cancellation") if isinstance(probes.get("cancellation"), dict) else {}
    server_stop = verify_server_stop_evidence(cancellation_evidence, cancel_result.get("server_request_id"))
    cancel_result.update({"server_stop_verified": server_stop["server_stop_verified"],
                          "server_stop_status": server_stop["status"],
                          "server_stop_reason": server_stop["reason"],
                          "server_stop_evidence_sha256": cancellation_evidence_sha256})
    probes["cancellation"] = cancel_result
    probes["scheduler_priority"] = verify_scheduler_priority_evidence(scheduler_evidence)
    probes["scheduler_priority"]["evidence_sha256"] = scheduler_evidence_sha256
    quality = quality_gate(summary)
    latency = evaluate_latency_budget(summary, args.warm_p95_latency_budget_seconds)
    matrix = build_evidence_matrix(args.mode, args.repeats, args.artifact_sha256,
                                   quality, latency, probes["scheduler_priority"], probes)
    report = {"label": args.label, "model": args.model, "base_url": args.base_url,
              "mode": args.mode,
              "qualification_evidence": args.mode == "qualification",
              "acceptance_status": matrix["status"],
              "accepted_for_unattended_delegation": matrix["accepted_for_unattended_delegation"],
              "config": {"mode": args.mode,"repeats": args.repeats, "concurrency": args.concurrency,
                         "max_tokens": args.max_tokens, "temperature": args.temperature,
                         "timeout_seconds": args.timeout, "context_tokens": args.context_tokens,
                         "context_seed": args.context_seed,
                         "cold_first": args.cold_first, "prompts": args.prompts,
                         "prompts_sha256": file_sha256(args.prompts),
                         "artifact_sha256": validate_artifact_sha256(
                             args.artifact_sha256,
                             required=(args.mode == "qualification")),
                         "warm_p95_latency_budget_seconds": validate_latency_budget(
                             args.warm_p95_latency_budget_seconds,
                             required=(args.mode == "qualification")),
                         "latency_budget_source": budget_provenance["source"],
                         "latency_budget_declared_for": budget_provenance["declared_for"],
                         "latency_budget_config_sha256": budget_provenance["config_sha256"]},
              "resources_before": resources_before, "resources_after": resource_snapshot(),
              "summary": summary,
              "gates": {"quality": quality, "latency": latency,
                        "scheduler_priority": probes["scheduler_priority"],
                        "evidence_matrix": matrix},
              "probes": probes, "rows": rows}
    pathlib.Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    if args.csv_out:
        write_csv(args.csv_out, rows)
    overall = report["summary"]["overall"]
    print(f"{args.label} [{args.mode}]: {overall['passed']}/{overall['total']} passed "
          f"warm median {report['summary']['warm']['seconds'].get('median')}s wrote {args.out}")

if __name__ == "__main__":
    main()
