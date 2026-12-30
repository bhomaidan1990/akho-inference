#!/usr/bin/env python3
# Benchmark an OpenAI-compatible endpoint against benchmark/prompts.json.
# Live endpoint required for live results. Records cold and warm latency,
# streaming TTFT, wall-clock token rates from provider usage, context,
# cancellation, errors, concurrency queueing, an interactive priority hook,
# correctness, repeats with statistics, and host resources when available.
import argparse, concurrent.futures, csv, json, math, os, pathlib, re, statistics
import subprocess, threading, time, urllib.error, urllib.request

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
            "recovery_seconds": recovery["seconds"], "recovery_ok": "alive" in recovery["text"].lower()}

def context_probe(base_url, model, api_key, target_tokens, timeout=180, temperature=0):
    if target_tokens <= 0:
        return {"skipped": True, "reason": "context target disabled"}
    filler = " ".join(["context"] * max(1, target_tokens - 32))
    prompt = filler + "\nIgnore the filler. Reply exactly: context-ready"
    result = call(base_url, model, api_key, prompt, timeout, 32, temperature)
    return {"target_tokens": target_tokens, "seconds": result["seconds"], "usage": result["usage"],
            "ok": "context-ready" in result["text"].lower(),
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
    selected = [cases[i % len(cases)] for i in range(max(1, parallel))]
    barrier = threading.Barrier(len(selected)); origin = time.perf_counter()
    def one(case):
        barrier.wait(timeout=10); started = time.perf_counter()
        result = call(base_url, model, api_key, case["prompt"], timeout, max_tokens, temperature)
        return {"case": case["id"], "start_offset_seconds": round(started - origin, 3),
                "seconds": result["seconds"], "ok": check(case, result["text"])}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(selected)) as pool:
        rows = list(pool.map(one, selected))
    return {"parallel": len(selected), "wall_seconds": round(time.perf_counter() - origin, 3),
            "rows": rows, "note": "parallel 1 measures serialized queue completion, not scheduler admission"}

def priority_probe(base_url, model, api_key, timeout=180, temperature=0):
    result = {}
    def background():
        try:
            result["background"] = call(base_url, model, api_key,
                "Write a detailed numbered list from 1 to 200.", timeout, 1024, temperature)
        except Exception as error:
            result["background"] = {"error": str(error)[:200]}
    thread = threading.Thread(target=background); started = time.perf_counter(); thread.start()
    time.sleep(0.25)
    interactive = call(base_url, model, api_key, "Reply exactly: interactive", timeout, 32, temperature)
    thread.join(timeout)
    return {"interactive_seconds": interactive["seconds"],
            "interactive_ok": "interactive" in interactive["text"].lower(),
            "background_seconds": result.get("background", {}).get("seconds"),
            "wall_seconds": round(time.perf_counter() - started, 3),
            "note": "endpoint hook only, Akho scheduler priority proof is backend Stage 6"}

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
    if case.get("expect_exact") is not None and text.strip() != case["expect_exact"]:
        return False
    lowered = text.lower()
    if any(needle.lower() not in lowered for needle in case.get("expect_contains", [])):
        return False
    if case.get("expect_regex") and not re.search(case["expect_regex"], text, re.I | re.S):
        return False
    if case.get("expect_json_keys") or case.get("expect_json_values") or case.get("expect_json_array") is not None:
        try:
            parsed = parse_json_text(text)
        except Exception:
            return False
        if case.get("expect_json_keys") and not all(key in parsed for key in case["expect_json_keys"]):
            return False
        if case.get("expect_json_values") and any(parsed.get(k) != v for k, v in case["expect_json_values"].items()):
            return False
        if case.get("expect_json_array") is not None and parsed != case["expect_json_array"]:
            return False
    return bool(text.strip())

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
        return {"passed": len(ok), "total": len(selected),
                "success_rate": round(len(ok) / len(selected), 3) if selected else None,
                "seconds": stats([row.get("seconds") for row in ok]),
                "decode_tokens_per_second_wall": stats(
                    [row.get("decode_tokens_per_second_wall") for row in ok]),
                "prompt_tokens_per_second_wall": stats(
                    [row.get("prompt_tokens_per_second_wall") for row in ok])}
    kinds = sorted({row["kind"] for row in rows})
    return {"overall": group(rows),
            "cold_first": group(rows[:1]), "warm": group(rows[1:]),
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
    args = p.parse_args()
    api_key = os.environ.get("BENCHMARK_API_KEY", "")
    cases = json.loads(pathlib.Path(args.prompts).read_text())
    resources_before = resource_snapshot(); rows = []
    for case in cases:
        for repeat in range(args.repeats):
            phase = "cold" if args.cold_first and not rows else "warm"
            try:
                result = call(args.base_url, args.model, api_key, case["prompt"],
                              args.timeout, args.max_tokens, args.temperature)
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": check(case, result["text"]), "seconds": result["seconds"],
                             "usage": result["usage"], "output_chars": len(result["text"]),
                             **{k: v for k, v in result.items() if k.endswith("_wall")}})
            except Exception as error:
                rows.append({"case": case["id"], "kind": case["kind"], "phase": phase, "repeat": repeat,
                             "ok": False, "error": str(error)[:300]})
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
