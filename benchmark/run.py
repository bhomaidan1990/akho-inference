#!/usr/bin/env python3
"""Benchmark an OpenAI-compatible endpoint against benchmark/prompts.json.

Usage:
  LLAMARACK_INFERENCE_API_KEY=... python3 benchmark/run.py \
    --base-url http://127.0.0.1:8888/v1 --model INSTANCE_SLUG \
    --label llamarack --repeats 3 --out benchmark/results-llamarack.json

For the Ollama baseline use its OpenAI-compatible /v1 endpoint with the
same prompts, repeats, temperature and max tokens, and record artifact
differences in the report. No result is produced without a live endpoint.
"""
import argparse, json, os, time, urllib.request, pathlib

def call(base_url, model, api_key, prompt):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 256,
        "temperature": 0,
        "stream": False,
    }).encode()
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
    )
    start = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode())
    elapsed = time.perf_counter() - start
    text = data["choices"][0]["message"]["content"]
    usage = data.get("usage") or {}
    return text, elapsed, usage

def check(case, text):
    lowered = text.lower()
    for needle in case.get("expect_contains", []):
        if needle.lower() not in lowered:
            return False
    keys = case.get("expect_json_keys")
    if keys:
        try:
            parsed = json.loads(text)
        except Exception:
            return False
        return all(k in parsed for k in keys)
    return bool(text.strip())

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    api_key = os.environ.get("BENCHMARK_API_KEY") or os.environ.get(
        "LLAMARACK_INFERENCE_API_KEY", "")
    cases = json.loads(pathlib.Path("benchmark/prompts.json").read_text())
    rows = []
    for case in cases:
        for repeat in range(args.repeats):
            try:
                text, elapsed, usage = call(
                    args.base_url, args.model, api_key, case["prompt"])
                rows.append({
                    "case": case["id"], "repeat": repeat, "ok": check(case, text),
                    "seconds": round(elapsed, 3), "usage": usage,
                    "output_chars": len(text),
                })
            except Exception as error:
                rows.append({
                    "case": case["id"], "repeat": repeat, "ok": False,
                    "error": str(error)[:300],
                })
    report = {"label": args.label, "model": args.model,
              "base_url": args.base_url, "repeats": args.repeats, "rows": rows}
    pathlib.Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    passed = sum(1 for r in rows if r["ok"])
    print(f"{args.label}: {passed}/{len(rows)} passed, wrote {args.out}")

if __name__ == "__main__":
    main()
