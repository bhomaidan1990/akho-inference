#!/usr/bin/env python3
# Benchmark an OpenAI-compatible endpoint against benchmark/prompts.json.
# Live endpoint required, no result is produced from a mock. Records wall
# clock seconds, provider usage, streaming time to first token, a bounded
# concurrency probe and a bad-model error probe.
import argparse, concurrent.futures, json, os, statistics, time, urllib.error, urllib.request, pathlib

MAX_TOKENS = 1024

def request(base_url, model, api_key, prompt, stream=False):
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": MAX_TOKENS, "temperature": 0, "stream": stream}).encode()
    return urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})

def call(base_url, model, api_key, prompt):
    start = time.perf_counter()
    with urllib.request.urlopen(request(base_url, model, api_key, prompt), timeout=180) as resp:
        data = json.loads(resp.read().decode())
    return data["choices"][0]["message"]["content"], time.perf_counter() - start, data.get("usage") or {}

def stream_probe(base_url, model, api_key, prompt):
    start = time.perf_counter(); ttft = None; chunks = 0
    with urllib.request.urlopen(request(base_url, model, api_key, prompt, True), timeout=180) as resp:
        for raw in resp:
            line = raw.decode(errors="ignore").strip()
            if line.startswith("data:") and "[DONE]" not in line:
                chunks += 1
                if ttft is None: ttft = time.perf_counter() - start
    return {"ttft_seconds": round(ttft, 3) if ttft else None,
            "total_seconds": round(time.perf_counter() - start, 3), "chunks": chunks}

def check(case, text):
    lowered = text.lower()
    if any(n.lower() not in lowered for n in case.get("expect_contains", [])): return False
    keys = case.get("expect_json_keys")
    if keys:
        try: parsed = json.loads(text.strip().strip("`").removeprefix("json").strip())
        except Exception: return False
        return all(k in parsed for k in keys)
    return bool(text.strip())

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", required=True); p.add_argument("--model", required=True)
    p.add_argument("--label", required=True); p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--concurrency", type=int, default=2); p.add_argument("--out", required=True)
    p.add_argument("--prompts", default="benchmark/prompts.json")
    args = p.parse_args()
    api_key = os.environ.get("BENCH_API_KEY") or os.environ.get("LLAMARACK_INFERENCE_API_KEY", "")
    cases = json.loads(pathlib.Path(args.prompts).read_text())
    rows = []
    for case in cases:
        for repeat in range(args.repeats):
            try:
                text, elapsed, usage = call(args.base_url, args.model, api_key, case["prompt"])
                rows.append({"case": case["id"], "kind": case["kind"], "repeat": repeat,
                             "ok": check(case, text), "seconds": round(elapsed, 3),
                             "usage": usage, "output_chars": len(text)})
            except Exception as error:
                rows.append({"case": case["id"], "kind": case["kind"], "repeat": repeat,
                             "ok": False, "error": str(error)[:300]})
    probes = {}
    try: probes["streaming"] = stream_probe(args.base_url, args.model, api_key, cases[0]["prompt"])
    except Exception as error: probes["streaming"] = {"error": str(error)[:300]}
    try:
        start = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            results = list(pool.map(lambda c: call(args.base_url, args.model, api_key, c["prompt"])[1],
                                    cases[:args.concurrency]))
        probes["concurrency"] = {"parallel": args.concurrency,
            "wall_seconds": round(time.perf_counter() - start, 3),
            "each_seconds": [round(r, 3) for r in results]}
    except Exception as error: probes["concurrency"] = {"error": str(error)[:300]}
    try:
        call(args.base_url, "no-such-model-benchmark", api_key, "hi")
        probes["bad_model"] = {"error_expected": True, "got": "success"}
    except urllib.error.HTTPError as error:
        probes["bad_model"] = {"error_expected": True, "http_status": error.code}
    except Exception as error:
        probes["bad_model"] = {"error_expected": True, "error": str(error)[:200]}
    ok_seconds = [r["seconds"] for r in rows if r.get("ok") and "seconds" in r]
    summary = {"passed": sum(1 for r in rows if r["ok"]), "total": len(rows),
               "median_ok_seconds": round(statistics.median(ok_seconds), 3) if ok_seconds else None,
               "max_ok_seconds": max(ok_seconds) if ok_seconds else None}
    report = {"label": args.label, "model": args.model, "base_url": args.base_url,
              "repeats": args.repeats, "summary": summary, "probes": probes, "rows": rows}
    pathlib.Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(f"{args.label}: {summary['passed']}/{summary['total']} passed median {summary['median_ok_seconds']}s wrote {args.out}")

if __name__ == "__main__":
    main()
