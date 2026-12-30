#!/usr/bin/env python3
import argparse
import ipaddress
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

READY = {"READY", "RUNNING", "LOADED", "ACTIVE"}
EVICTED = {"UNLOADED", "EVICTED", "STOPPED", "IDLE"}


def now():
    return datetime.now(timezone.utc).isoformat()


def is_private_host(host):
    if host in {"localhost", "llamarack"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return "." not in host


def extract_state(payload, slug):
    matches = []

    def walk(value):
        if isinstance(value, dict):
            identity = [str(value.get(k, "")) for k in ("slug", "id", "name", "model")]
            if slug in identity:
                matches.append(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(payload)
    candidates = matches or ([payload] if isinstance(payload, dict) else [])
    for item in candidates:
        for key in ("state", "status", "runtime_state", "runtimeState"):
            if isinstance(item.get(key), str):
                return item[key].upper()
        runtime = item.get("runtime")
        if isinstance(runtime, dict):
            for key in ("state", "status"):
                if isinstance(runtime.get(key), str):
                    return runtime[key].upper()
        if isinstance(runtime, str):
            return runtime.upper()
    return None


class Client:
    def __init__(self, base_url, inference_key, management_key, status_template, timeout):
        self.base_url = base_url.rstrip("/")
        self.inference_key = inference_key
        self.management_key = management_key
        self.status_template = status_template
        self.timeout = timeout

    def request(self, method, url, key=None, body=None, stream=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                if stream:
                    chunks = []
                    first_chunk_at = None
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        if first_chunk_at is None:
                            first_chunk_at = time.monotonic() - started
                        chunks.append(payload)
                    return {
                        "ok": True,
                        "status": response.status,
                        "seconds": time.monotonic() - started,
                        "first_chunk_seconds": first_chunk_at,
                        "chunks": len(chunks),
                    }
                raw = response.read()
                parsed = json.loads(raw) if raw else {}
                return {
                    "ok": True,
                    "status": response.status,
                    "seconds": time.monotonic() - started,
                    "body": parsed,
                }
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            return {
                "ok": False,
                "status": error.code,
                "seconds": time.monotonic() - started,
                "error": raw[:500],
            }
        except Exception as error:
            return {
                "ok": False,
                "status": None,
                "seconds": time.monotonic() - started,
                "error": str(error)[:500],
            }

    def chat(self, slug, prompt, max_tokens=16, stream=False):
        return self.request(
            "POST",
            self.base_url + "/v1/chat/completions",
            self.inference_key,
            {
                "model": slug,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": 0,
                "stream": stream,
            },
            stream=stream,
        )

    def instance_state(self, slug):
        url = self.status_template.format(slug=urllib.parse.quote(slug, safe=""))
        result = self.request("GET", url, self.management_key)
        state = extract_state(result.get("body"), slug) if result["ok"] else None
        return state, {k: v for k, v in result.items() if k != "body"}


def public_result(result):
    copy = dict(result)
    body = copy.pop("body", None)
    if isinstance(body, dict):
        choices = body.get("choices")
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            copy["content"] = str(message.get("content", ""))[:200]
        if isinstance(body.get("data"), list):
            copy["models"] = [item.get("id") for item in body["data"] if isinstance(item, dict)]
    return copy


def run(args):
    evidence = {
        "started_at": now(),
        "mode": "dry-run" if args.dry_run else "live",
        "base_url": args.base_url,
        "victim": args.victim,
        "pressure": args.pressure,
        "checks": {},
        "events": [],
        "result": "NOT RUN",
    }

    def event(name, detail):
        evidence["events"].append({"at": now(), "name": name, "detail": detail})

    def check(name, passed):
        evidence["checks"][name] = "PASS" if passed else "FAIL"
        return passed

    host = urllib.parse.urlparse(args.base_url).hostname or ""
    if not is_private_host(host):
        evidence["error"] = "base URL host must be loopback, private, or a Docker service name"
        return evidence, 2
    if args.victim == args.pressure:
        evidence["error"] = "victim and pressure slugs must differ"
        return evidence, 2
    if args.dry_run:
        evidence["checks"]["config"] = "PASS"
        evidence["checks"]["live_eviction"] = "NOT RUN"
        event("dry_run", "configuration valid, no network request made")
        return evidence, 0
    if not args.confirm_pressure:
        evidence["error"] = "live run requires --confirm-pressure"
        return evidence, 2
    if not args.status_url_template or "{slug}" not in args.status_url_template:
        evidence["error"] = "status URL template with {slug} is required"
        return evidence, 2
    inference_key = os.environ.get(args.inference_key_env, "")
    management_key = os.environ.get(args.management_key_env, "")
    if not inference_key or not management_key:
        evidence["error"] = "inference and management keys must be set in named environment variables"
        return evidence, 2

    client = Client(
        args.base_url,
        inference_key,
        management_key,
        args.status_url_template,
        args.timeout,
    )
    health = client.request("GET", args.base_url.rstrip("/") + "/health")
    event("health", public_result(health))
    if not check("health", health["ok"]):
        evidence["result"] = "FAIL"
        return evidence, 1
    models = client.request("GET", args.base_url.rstrip("/") + "/v1/models", inference_key)
    model_ids = public_result(models).get("models", [])
    event("discovery", public_result(models))
    if not check("both_instances_discovered", args.victim in model_ids and args.pressure in model_ids):
        evidence["result"] = "FAIL"
        return evidence, 1

    warm = client.chat(args.victim, "Reply with the single word: ready")
    event("victim_warm", public_result(warm))
    state, status_result = client.instance_state(args.victim)
    event("victim_state_after_warm", {"state": state, "request": status_result})
    if not check("victim_ready", warm["ok"] and state in READY):
        evidence["result"] = "FAIL"
        return evidence, 1

    active_result = {}
    active_started = threading.Event()

    def active_request():
        active_started.set()
        active_result.update(
            client.chat(
                args.victim,
                "Count slowly from 1 to 200, one number per line.",
                max_tokens=args.active_max_tokens,
                stream=True,
            )
        )

    thread = threading.Thread(target=active_request, daemon=True)
    thread.start()
    active_started.wait(timeout=5)
    time.sleep(args.active_lead_seconds)
    event("active_started", {"victim": args.victim})
    pressure = client.chat(args.pressure, "Reply with the single word: pressure")
    event("pressure_chat", public_result(pressure))
    thread.join(timeout=args.timeout)
    event("active_finished", public_result(active_result))
    check("active_request_protected", bool(active_result.get("ok")) and active_result.get("chunks", 0) > 0)
    check("pressure_request_succeeded", pressure["ok"])

    deadline = time.monotonic() + args.eviction_timeout
    evicted_state = None
    while time.monotonic() < deadline:
        evicted_state, status_result = client.instance_state(args.victim)
        event("victim_state_poll", {"state": evicted_state, "request": status_result})
        if evicted_state in EVICTED:
            break
        time.sleep(args.poll_interval)
    check("victim_evicted_under_pressure", evicted_state in EVICTED)

    reload_result = client.chat(args.victim, "Reply with the single word: reloaded")
    event("victim_reload", public_result(reload_result))
    reload_state, status_result = client.instance_state(args.victim)
    event("victim_state_after_reload", {"state": reload_state, "request": status_result})
    check("victim_reload_ready", reload_result["ok"] and reload_state in READY)

    passed = all(value == "PASS" for value in evidence["checks"].values())
    evidence["result"] = "PASS" if passed else "FAIL"
    evidence["finished_at"] = now()
    return evidence, 0 if passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prove LlamaRack resource-pressure eviction safely.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--victim", required=True)
    parser.add_argument("--pressure", required=True)
    parser.add_argument("--status-url-template", default=os.environ.get("LLAMARACK_INSTANCE_STATUS_URL_TEMPLATE", ""))
    parser.add_argument("--inference-key-env", default="LLAMARACK_INFERENCE_API_KEY")
    parser.add_argument("--management-key-env", default="LLAMARACK_MANAGEMENT_API_KEY")
    parser.add_argument("--output", default="pressure-eviction-evidence.json")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--eviction-timeout", type=float, default=60)
    parser.add_argument("--poll-interval", type=float, default=1)
    parser.add_argument("--active-lead-seconds", type=float, default=1)
    parser.add_argument("--active-max-tokens", type=int, default=512)
    parser.add_argument("--confirm-pressure", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    evidence, code = run(args)
    evidence.setdefault("finished_at", now())
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(evidence, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(evidence["result"], args.output)
    return code


if __name__ == "__main__":
    sys.exit(main())
