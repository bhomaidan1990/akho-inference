#!/usr/bin/env python3
# Benchmark an OpenAI-compatible endpoint against benchmark/prompts.json.
# Live endpoint required for live results. Records cold and warm latency,
# streaming TTFT, wall-clock token rates from provider usage, context,
# cancellation, errors, concurrency queueing, an interactive overlap hook,
# correctness, repeats with statistics, and host resources when available.
import argparse, concurrent.futures, csv, ipaddress, json, math, os, pathlib, re, statistics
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

def validate_args(args):
    ranges = (("repeats", args.repeats, 1, 100), ("concurrency", args.concurrency, 1, 32),
              ("max_tokens", args.max_tokens, 1, 32768), ("temperature", args.temperature, 0, 2),
              ("timeout", args.timeout, 0.001, 3600))
    for name, value, low, high in ranges:
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
    if args.context_tokens != 0 and not 128 <= args.context_tokens <= 1048576:
        raise ValueError("context_tokens must be 0 or between 128 and 1048576")
    validate_base_url(args.base_url)

def payload(model, prompt, stream, max_tokens, temperature):
    return json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "temperature": temperature, "stream": stream}).encode()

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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    seconds = time.perf_counter() - start
    usage = data.get("usage") or {}
    return {"text": data["choices"][0]["message"]["content"], "seconds": round(seconds, 3),
            "usage": usage, **rates(usage, seconds)}

def stream_probe(base_url, model, api_key, prompt, timeout=180, max_tokens=1024, temperature=0):
    start = time.perf_counter(); ttft = None; chunks = 0; chars = 0; usage = {}
    req = make_request(base_url, model, api_key, prompt, True, max_tokens, temperature)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode(errors="ignore").strip()
            if not line.startswith("data:") or "[DONE]" in line:
                continue
            chunks += 1
            if ttft is None:
                ttft = time.perf_counter() - start
            try:
                event = json.loads(line[5:].strip())
                usage = event.get("usage") or usage
                chars += len((event.get("choices") or [{}])[0].get("delta", {}).get("content") or "")
            except Exception:
                pass
    seconds = time.perf_counter() - start
    return {"ttft_seconds": round(ttft, 3) if ttft is not None else None,
            "total_seconds": round(seconds, 3), "chunks": chunks, "output_chars": chars,
            "usage": usage, **rates(usage, seconds)}

def cancel_probe(base_url, model, api_key, timeout=180, temperature=0):
    prompt = "Count slowly from 1 to 500, one number per line."
    req = make_request(base_url, model, api_key, prompt, True, 1024, temperature)
    start = time.perf_counter(); chunks = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            if raw.decode(errors="ignore").strip().startswith("data:"):
                chunks += 1
                if chunks >= 3:
                    break
    cancelled = time.perf_counter()
    recovery = call(base_url, model, api_key, "Reply exactly: alive", timeout, 32, temperature)
    return {"chunks_before_cancel": chunks, "cancel_after_seconds": round(cancelled - start, 3),
            "recovery_seconds": recovery["seconds"], "recovery_ok": recovery["text"].strip().lower() == "alive"}

def context_probe(base_url, model, api_key, target_tokens, timeout=180, temperature=0):
    if target_tokens <= 0:
        return {"skipped": True, "reason": "context target disabled"}
    filler = " ".join(["context"] * max(1, target_tokens - 32))
    prompt = filler + "\nIgnore the filler. Reply exactly: context-ready"
    result = call(base_url, model, api_key, prompt, timeout, 32, temperature)
    return {"target_tokens": target_tokens, "seconds": result["seconds"], "usage": result["usage"],
            "ok": result["text"].strip().lower() == "context-ready",
            **{k: v for k, v in result.items() if k.endswith("_wall")}}

def error_probe(base_url, model, api_key, timeout=180):
    probes = {}
    for name, probe_model, key in (("bad_model", "no-such-model-benchmark", api_key),
                                   ("bad_auth", model, "invalid-benchmark-key")):
        try:
            call(base_url, probe_model, key, "hi", timeout, 8, 0)
            probes[name] = {"error_expected": True, "got": "success", "ok": False}
        except urllib.error.HTTPError as error:
            probes[name] = {"error_expected": True, "http_status": error.code, "ok": error.code >= 400}
        except Exception as error:
            probes[name] = {"error_expected": True, "error": str(error)[:200], "ok": False}
    return probes

def concurrency_probe(base_url, model, api_key, cases, parallel, timeout=180, max_tokens=1024, temperature=0):
    if not cases or not 1 <= parallel <= 32:
        raise ValueError("concurrency probe requires cases and parallel between 1 and 32")
    selected = [cases[i % len(cases)] for i in range(parallel)]
    barrier = threading.Barrier(len(selected)); origin = time.perf_counter()
    def one(case):
        barrier.wait(timeout=10); started = time.perf_counter()
        result = call(base_url, model, api_key, case["prompt"], timeout, max_tokens, temperature)
        return {"case": case["id"], "start_offset_seconds": round(started - origin, 3),
                "seconds": result["seconds"], "ok": check(case, result["text"])}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(selected)) as pool:
        rows = list(pool.map(one, selected))
    return {"parallel": len(selected), "wall_seconds": round(time.perf_counter() - origin, 3),
            "rows": rows, "note": "one client request; no queue or scheduler admission is measured" if parallel == 1 else "simultaneous client requests; endpoint may serialize them, scheduler admission is not measured"}

def priority_probe(base_url, model, api_key, timeout=180, temperature=0):
    active = threading.Event(); done = threading.Event(); result = {}
    def background():
        started = time.perf_counter(); chunks = 0
        try:
            req = make_request(base_url, model, api_key,
                "Write a detailed numbered list from 1 to 200.", True, 1024, temperature)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw in resp:
                    line = raw.decode(errors="ignore").strip()
                    if not line.startswith("data:") or "[DONE]" in line:
                        continue
                    chunks += 1
                    if chunks == 1:
                        result["background_first_chunk_seconds"] = round(time.perf_counter() - started, 3)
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
                "note": "background stream did not produce a first chunk; overlap not proven",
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
            "note": "endpoint overlap hook only; active background stream proven by first chunk, Akho scheduler priority is backend Stage 6 proof"}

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
    clean = [float(v) for v in values if isinstance(v, (int, float))]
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
        return {"passed": len(ok), "failed": len(failed), "total": len(selected),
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

def write_csv(path, rows):
    fields = ["case", "kind", "phase", "repeat", "ok", "seconds", "prompt_tokens", "completion_tokens",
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
        return {"ok": False, "error": str(error)[:300]}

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
    args = p.parse_args(); validate_args(args)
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
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": check(case, result["text"]), "seconds": result["seconds"],
                             "usage": result["usage"], "output_chars": len(result["text"]),
                             **{k: v for k, v in result.items() if k.endswith("_wall")}})
            except Exception as error:
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": False, "seconds": round(time.perf_counter() - started, 3),
                             "error": str(error)[:300]})
    probes = {}
    if not args.skip_probes:
        probes["streaming"] = guarded("streaming", lambda: stream_probe(
            args.base_url, args.model, api_key, cases[0]["prompt"], args.timeout, args.max_tokens, args.temperature))
        probes["context"] = guarded("context", lambda: context_probe(
            args.base_url, args.model, api_key, args.context_tokens, args.timeout, args.temperature))
        probes["cancellation"] = guarded("cancellation", lambda: cancel_probe(
            args.base_url, args.model, api_key, args.timeout, args.temperature))
        probes["errors"] = guarded("errors", lambda: error_probe(
            args.base_url, args.model, api_key, args.timeout))
        probes["concurrency"] = guarded("concurrency", lambda: concurrency_probe(
            args.base_url, args.model, api_key, cases, args.concurrency, args.timeout,
            args.max_tokens, args.temperature))
        probes["interactive_priority_hook"] = guarded("priority", lambda: priority_probe(
            args.base_url, args.model, api_key, args.timeout, args.temperature))
    report = {"label": args.label, "model": args.model, "base_url": args.base_url,
              "config": {"repeats": args.repeats, "concurrency": args.concurrency,
                         "max_tokens": args.max_tokens, "temperature": args.temperature,
                         "timeout_seconds": args.timeout, "context_tokens": args.context_tokens,
                         "cold_first": args.cold_first, "prompts": args.prompts},
              "resources_before": resources_before, "resources_after": resource_snapshot(),
              "summary": summarize(rows), "probes": probes, "rows": rows}
    pathlib.Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    if args.csv_out:
        write_csv(args.csv_out, rows)
    overall = report["summary"]["overall"]
    print(f"{args.label}: {overall['passed']}/{overall['total']} passed "
          f"warm median {report['summary']['warm']['seconds'].get('median')}s wrote {args.out}")

if __name__ == "__main__":
    main()
