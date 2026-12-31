#!/usr/bin/env python3
import argparse
import ipaddress
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

READY = {"READY", "RUNNING", "LOADED", "ACTIVE"}
EVICTED = {"EVICTED"}
UNLOADED = {"UNLOADED", "EVICTED", "STOPPED", "IDLE"}


def now():
    return datetime.now(timezone.utc).isoformat()


def is_private_host(host):
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return bool(host) and "." not in host and all(c.isalnum() or c in "_-" for c in host)


def validate_private_url(url, label, require_slug=False):
    if require_slug and "{slug}" not in url:
        raise ValueError(label + " must contain {slug}")
    probe = url.replace("{slug}", "slug")
    parsed = urllib.parse.urlsplit(probe)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(label + " must be a private HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(label + " must not contain credentials, query, or fragment")
    if not is_private_host(parsed.hostname):
        raise ValueError(label + " host must be loopback, private, link-local, localhost, or a single-label service name; credentials are never sent to public hosts")
    return url.rstrip("/")


def extract_instance(payload, slug):
    matches = []
    def walk(value):
        if isinstance(value, dict):
            if value.get("slug") == slug:
                matches.append(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(payload)
    return matches[0] if len(matches) == 1 else None


def extract_state(payload, slug):
    item = extract_instance(payload, slug)
    if item is None:
        return None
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


def extract_cause(payload, slug):
    item = extract_instance(payload, slug)
    if item is None:
        return None
    sources = [item, item.get("runtime") if isinstance(item.get("runtime"), dict) else {}]
    for source in sources:
        for key in ("eviction_reason", "evict_reason", "cause", "reason",
                    "last_transition_reason", "transition_reason", "unload_reason"):
            if isinstance(source.get(key), str) and source[key].strip():
                return source[key].strip()[:300]
    return None


def validate_instance_identity(payload, slug):
    item = extract_instance(payload, slug)
    if item is None or item.get("slug") != slug:
        return None
    instance_id = item.get("id")
    if not isinstance(instance_id, str) or not instance_id.strip():
        return None
    if "instance_id" in item and item.get("instance_id") != instance_id:
        return None
    runtime = item.get("runtime")
    if not isinstance(runtime, dict):
        return None
    if runtime.get("instance_id") != instance_id:
        return None
    if "slug" in runtime and runtime.get("slug") != slug:
        return None
    return item


def extract_transition_marker(payload, slug):
    item = extract_instance(payload, slug)
    if item is None:
        return None
    sources = [item, item.get("runtime") if isinstance(item.get("runtime"), dict) else {}]
    for source in sources:
        for key in ("transition_id", "state_transition_id", "last_transition_at",
                    "transition_at", "state_changed_at", "updated_at", "revision"):
            value = source.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value)
    return None


def cause_proves_pressure(cause):
    if not cause:
        return False
    lowered = cause.lower()
    if any(word in lowered for word in ("idle", "manual", "stop", "shutdown", "timeout")):
        return False
    resource = any(word in lowered for word in ("pressure", "capacity", "vram", "resource", "memory"))
    eviction = any(word in lowered for word in ("evict", "pressure", "capacity"))
    return resource and eviction

def eviction_state_ok(state, cause):
    return state == "EVICTED" and cause_proves_pressure(cause)


def eviction_log_markers(lines):
    markers = []
    for line in lines or []:
        if not isinstance(line, str):
            continue
        text = line.strip()
        if text == "evicted for resource pressure" or text.endswith("\tevicted for resource pressure"):
            markers.append(text[:300])
    return markers


def genuine_eviction_ok(state, cause, initial_log_count, post_log_count):
    return (state in ("EVICTED", "UNLOADED") and cause_proves_pressure(cause)
            and isinstance(initial_log_count, int) and isinstance(post_log_count, int)
            and post_log_count > initial_log_count)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

OPENER = urllib.request.build_opener(NoRedirect)


def resource_snapshot():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            name, used, total, util = [part.strip() for part in out.stdout.strip().splitlines()[0].split(",")]
            return {"gpu": name, "vram_used_mib": int(used), "vram_total_mib": int(total),
                    "utilization_percent": int(util)}
    except Exception:
        pass
    return {"gpu": None, "vram_used_mib": None, "vram_total_mib": None, "utilization_percent": None}


def cancel_thread(thread, response_holder, grace_seconds=5):
    response = (response_holder or {}).get("response")
    if response is not None:
        try:
            raw = getattr(getattr(response, "fp", None), "raw", None)
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                sock.shutdown(2)
        except Exception:
            pass
        try:
            response.close()
        except Exception:
            pass
    thread.join(timeout=grace_seconds)
    return not thread.is_alive()


class Client:
    def __init__(self, base_url, inference_key, management_key, status_template, timeout, stop_template=""):
        self.base_url = base_url.rstrip("/")
        self.inference_key = inference_key
        self.management_key = management_key
        self.status_template = status_template
        self.stop_template = stop_template
        self.timeout = timeout

    def request(self, method, url, key=None, body=None, stream=False, on_first_chunk=None, response_holder=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        started = time.monotonic()
        try:
            with OPENER.open(req, timeout=self.timeout) as response:
                if response_holder is not None:
                    response_holder["response"] = response
                if stream:
                    chunks = []
                    empty_chunks = 0
                    error_events = 0
                    first_chunk_at = None
                    done_seen = False
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            done_seen = True
                            break
                        try:
                            event = json.loads(payload)
                        except Exception:
                            error_events += 1
                            continue
                        choices = event.get("choices") if isinstance(event, dict) else None
                        delta = choices[0].get("delta") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
                        content = delta.get("content") if isinstance(delta, dict) else None
                        if not isinstance(event, dict) or event.get("error"):
                            error_events += 1
                            continue
                        if not isinstance(content, str) or not content:
                            empty_chunks += 1
                            continue
                        if first_chunk_at is None:
                            first_chunk_at = time.monotonic() - started
                            if on_first_chunk:
                                on_first_chunk(first_chunk_at)
                        chunks.append(content)
                    return {
                        "ok": bool(chunks) and error_events == 0 and done_seen,
                        "done_seen": done_seen,
                        "status": response.status,
                        "seconds": time.monotonic() - started,
                        "first_chunk_seconds": first_chunk_at,
                        "chunks": len(chunks),
                        "content_chunks": len(chunks),
                        "empty_chunks": empty_chunks,
                        "error_events": error_events,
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

    def chat(self, slug, prompt, max_tokens=16, stream=False, on_first_chunk=None, response_holder=None):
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
            on_first_chunk=on_first_chunk,
            response_holder=response_holder,
        )

    def instance_state(self, slug):
        url = self.status_template.format(slug=urllib.parse.quote(slug, safe=""))
        result = self.request("GET", url, self.management_key)
        body = result.get("body") if result["ok"] else None
        state = cause = marker = None
        identity_ok = False
        if isinstance(body, dict) and body.get("slug") == slug:
            runtime = self.request("GET", url.rstrip("/") + "/runtime", self.management_key)
            runtime_body = runtime.get("body") if runtime["ok"] else None
            if isinstance(runtime_body, dict):
                merged = dict(body)
                merged["runtime"] = runtime_body
                if validate_instance_identity(merged, slug) is not None:
                    identity_ok = True
                    state = extract_state(merged, slug)
                    cause = extract_cause(merged, slug)
                    marker = extract_transition_marker(merged, slug)
                    result = runtime
        detail = {k: v for k, v in result.items() if k != "body"}
        detail.update({"matched_slug": slug if identity_ok and state is not None else None,
                       "identity_valid": identity_ok, "cause": cause,
                       "transition_marker": marker})
        return state, detail

    def instance_logs(self, slug):
        url = self.status_template.format(slug=urllib.parse.quote(slug, safe=""))
        result = self.request("GET", url.rstrip("/") + "/logs", self.management_key)
        body = result.get("body") if result["ok"] else None
        lines = body.get("lines") if isinstance(body, dict) else None
        return lines if isinstance(lines, list) else []

    def stop_instance(self, slug):
        if not self.stop_template:
            return {"ok": False, "status": None, "error": "stop URL template not configured"}
        url = self.stop_template.format(slug=urllib.parse.quote(slug, safe=""))
        result = self.request("POST", url, self.management_key, {})
        return {k: v for k, v in result.items() if k != "body"}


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



def validate_config(args):
    validate_private_url(args.base_url, "base URL")
    if args.status_url_template:
        validate_private_url(args.status_url_template, "status URL template", require_slug=True)
    if getattr(args, "stop_url_template", ""):
        validate_private_url(args.stop_url_template, "stop URL template", require_slug=True)
    if args.victim == args.pressure:
        raise ValueError("victim and pressure slugs must differ")
    ranges = (("timeout", args.timeout, 0.001, 3600),
              ("eviction_timeout", args.eviction_timeout, 0.001, 3600),
              ("poll_interval", args.poll_interval, 0.001, 60),
              ("active_lead_seconds", args.active_lead_seconds, 0, 60),
              ("active_max_tokens", args.active_max_tokens, 1, 32768))
    for name, value, low, high in ranges:
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
    victim_priority = getattr(args, "victim_priority", None)
    pressure_priority = getattr(args, "pressure_priority", None)
    if victim_priority is None or pressure_priority is None or pressure_priority <= victim_priority:
        raise ValueError("pressure priority must be greater than victim priority")
    budget = getattr(args, "vram_budget_mib", None)
    victim_vram = getattr(args, "victim_vram_mib", None)
    pressure_vram = getattr(args, "pressure_vram_mib", None)
    capacity = getattr(args, "capacity_instances", None)
    if capacity is not None and capacity != 1:
        raise ValueError("capacity_instances must be 1 for this proof")
    for name, value in (("vram_budget_mib", budget), ("victim_vram_mib", victim_vram),
                        ("pressure_vram_mib", pressure_vram)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(name + " must be a positive integer")
    if budget >= victim_vram + pressure_vram:
        raise ValueError("VRAM budget must be smaller than victim plus pressure VRAM")


def run(args):
    evidence = {
        "started_at": now(),
        "mode": "dry-run" if args.dry_run else "live",
        "base_url": args.base_url,
        "victim": args.victim,
        "pressure": args.pressure,
        "config": {
            "victim_priority": getattr(args, "victim_priority", None),
            "pressure_priority": getattr(args, "pressure_priority", None),
            "vram_budget_mib": getattr(args, "vram_budget_mib", None),
            "victim_vram_mib": getattr(args, "victim_vram_mib", None),
            "pressure_vram_mib": getattr(args, "pressure_vram_mib", None),
            "capacity_instances": getattr(args, "capacity_instances", None),
        },
        "resources": {},
        "checks": {},
        "events": [],
        "result": "NOT RUN",
    }

    def event(name, detail):
        evidence["events"].append({"at": now(), "name": name, "detail": detail})

    def check(name, passed):
        evidence["checks"][name] = "PASS" if passed else "FAIL"
        return passed

    try:
        validate_config(args)
    except ValueError as error:
        evidence["error"] = str(error)
        return evidence, 2
    if args.dry_run:
        evidence["checks"]["config"] = "PASS"
        evidence["checks"]["live_eviction"] = "NOT RUN"
        event("dry_run", "configuration valid, no network request made")
        return evidence, 0
    if not args.confirm_pressure:
        evidence["error"] = "live run requires --confirm-pressure"
        return evidence, 2
    if not args.status_url_template:
        evidence["error"] = "status URL template with {slug} is required"
        return evidence, 2
    inference_key = os.environ.get(args.inference_key_env, "")
    management_key = os.environ.get(args.management_key_env, "")
    if not inference_key or not management_key:
        evidence["error"] = "inference and management keys must be set in named environment variables"
        return evidence, 2

    client = Client(args.base_url, inference_key, management_key,
                    args.status_url_template, args.timeout,
                    getattr(args, "stop_url_template", ""))
    initial_states = {}
    initial_causes = {}
    initial_markers = {}
    initial_eviction_logs = {}
    cleanup_done = False

    def restore_state(slug, desired):
        current, detail = client.instance_state(slug)
        event("cleanup_state_before_restore", {"slug": slug, "state": current, "desired": desired, "request": detail})
        if desired in READY and current not in READY:
            result = client.chat(slug, "Reply with the single word: ready")
            event("cleanup_reload", {"slug": slug, "result": public_result(result)})
        elif desired not in READY and current != desired:
            result = client.stop_instance(slug)
            event("cleanup_stop", {"slug": slug, "result": result})
        restored, detail = client.instance_state(slug)
        event("cleanup_state_after_restore", {"slug": slug, "state": restored, "desired": desired, "request": detail})
        return restored == desired

    def cleanup():
        nonlocal cleanup_done
        if cleanup_done or not initial_states:
            return True
        cleanup_done = True
        evidence["resources"]["cleanup_before"] = resource_snapshot()
        results = {}
        for slug in (args.pressure, args.victim):
            if slug in initial_states:
                results[slug] = restore_state(slug, initial_states[slug])
        evidence["resources"]["cleanup_after"] = resource_snapshot()
        return check("cleanup_restore_state", bool(results) and all(results.values()))

    def finish(code):
        if initial_states:
            cleanup()
        passed = code == 0 and all(value == "PASS" for value in evidence["checks"].values())
        evidence["result"] = "PASS" if passed else "FAIL"
        evidence["finished_at"] = now()
        return evidence, 0 if passed else 1

    capacity_proof = args.capacity_instances == 1 or (
        args.vram_budget_mib and args.victim_vram_mib and args.pressure_vram_mib
        and args.vram_budget_mib < args.victim_vram_mib + args.pressure_vram_mib)
    check("capacity_pressure_configured", bool(capacity_proof))
    evidence["resources"]["before"] = resource_snapshot()
    health = client.request("GET", args.base_url.rstrip("/") + "/health")
    event("health", public_result(health))
    if not check("health", health["ok"]):
        return finish(1)
    models = client.request("GET", args.base_url.rstrip("/") + "/v1/models", inference_key)
    model_ids = public_result(models).get("models", [])
    event("discovery", public_result(models))
    if not check("both_instances_discovered", args.victim in model_ids and args.pressure in model_ids):
        return finish(1)
    for slug in (args.victim, args.pressure):
        state, detail = client.instance_state(slug)
        initial_states[slug] = state
        initial_causes[slug] = detail.get("cause")
        initial_markers[slug] = detail.get("transition_marker")
        initial_eviction_logs[slug] = eviction_log_markers(client.instance_logs(slug))
        event("initial_state", {"slug": slug, "state": state, "cause": detail.get("cause"),
                                "transition_marker": detail.get("transition_marker"), "request": detail})
    if not check("initial_states_exact_slug", all(state is not None for state in initial_states.values())):
        return finish(1)

    warm = client.chat(args.victim, "Reply with the single word: ready")
    event("victim_warm", public_result(warm))
    state, status_result = client.instance_state(args.victim)
    event("victim_state_after_warm", {"state": state, "request": status_result})
    evidence["resources"]["victim_ready"] = resource_snapshot()
    if not check("victim_ready", warm["ok"] and state in READY):
        return finish(1)

    active_result = {}
    first_chunk = threading.Event()
    response_holder = {}

    def active_request():
        active_result.update(client.chat(
            args.victim, "Count slowly from 1 to 200, one number per line.",
            max_tokens=args.active_max_tokens, stream=True,
            on_first_chunk=lambda seconds: first_chunk.set(),
            response_holder=response_holder))

    thread = threading.Thread(target=active_request, daemon=True)
    thread.start()
    if not first_chunk.wait(timeout=min(args.timeout, 30)):
        event("active_first_chunk_timeout", {"victim": args.victim})
        cleaned = cancel_thread(thread, response_holder)
        check("active_stream_cancelled_cleaned", cleaned)
        check("active_first_chunk_before_pressure", False)
        return finish(1)
    if args.active_lead_seconds:
        time.sleep(args.active_lead_seconds)
    pre_state, pre_detail = client.instance_state(args.victim)
    event("victim_state_immediately_before_pressure", {"state": pre_state, "request": pre_detail})
    check("victim_ready_immediately_before_pressure", pre_state in READY)
    if pre_state not in READY:
        return finish(1)
    evidence["resources"]["active_before_pressure"] = resource_snapshot()
    event("active_first_chunk", {"victim": args.victim, "active_before_pressure": thread.is_alive()})
    if not check("active_first_chunk_before_pressure", thread.is_alive()):
        return finish(1)
    pressure_started = time.monotonic()
    pressure = client.chat(args.pressure, "Reply with the single word: pressure")
    pressure_finished = time.monotonic()
    evidence["timing"] = {"pressure_started_monotonic": pressure_started,
                          "pressure_seconds": pressure_finished - pressure_started}
    event("pressure_chat", public_result(pressure))
    evidence["resources"]["after_pressure"] = resource_snapshot()
    thread.join(timeout=args.timeout)
    if thread.is_alive():
        event("active_join_timeout_abort", {"victim": args.victim})
        cleaned = cancel_thread(thread, response_holder)
        check("active_stream_cancelled_cleaned", cleaned)
        check("active_request_protected", False)
        check("pressure_request_succeeded", pressure["ok"])
        return finish(1)
    event("active_finished", public_result(active_result))
    check("active_request_protected", bool(active_result.get("ok")) and active_result.get("chunks", 0) > 0
          and active_result.get("first_chunk_seconds") is not None)
    if not pressure["ok"]:
        state, detail = client.instance_state(args.victim)
        event("victim_state_after_active_before_pressure_retry", {"state": state, "request": detail})
        check("victim_not_evicted_while_active", state in READY)
        pressure_started = time.monotonic()
        pressure = client.chat(args.pressure, "Reply with the single word: pressure")
        pressure_finished = time.monotonic()
        evidence["timing"]["pressure_retry_seconds"] = pressure_finished - pressure_started
        event("pressure_chat_retry_after_active", public_result(pressure))
        evidence["resources"]["after_pressure_retry"] = resource_snapshot()
    check("pressure_request_succeeded", pressure["ok"])
    pressure_state, pressure_detail = client.instance_state(args.pressure)
    event("pressure_state_after_request", {"state": pressure_state, "request": pressure_detail})
    check("pressure_instance_ready_exact_slug", pressure_state in READY)

    deadline = time.monotonic() + args.eviction_timeout
    evicted_state = None
    eviction_cause = None
    eviction_marker = None
    post_eviction_logs = []
    while time.monotonic() < deadline:
        evicted_state, status_result = client.instance_state(args.victim)
        eviction_cause = status_result.get("cause")
        eviction_marker = status_result.get("transition_marker")
        post_eviction_logs = eviction_log_markers(client.instance_logs(args.victim))
        if not eviction_cause and len(post_eviction_logs) > len(initial_eviction_logs.get(args.victim, [])):
            eviction_cause = "evicted for resource pressure"
            eviction_marker = post_eviction_logs[-1]
        event("victim_state_poll", {"state": evicted_state, "cause": eviction_cause,
                                    "transition_marker": eviction_marker,
                                    "eviction_log_count": len(post_eviction_logs),
                                    "request": status_result})
        if evicted_state == "EVICTED" or genuine_eviction_ok(
                evicted_state, eviction_cause,
                len(initial_eviction_logs.get(args.victim, [])), len(post_eviction_logs)):
            evidence["timing"]["eviction_observed_after_pressure_seconds"] = time.monotonic() - pressure_started
            evidence["timing"]["eviction_observed_after_pressure_finished_seconds"] = time.monotonic() - pressure_finished
            break
        time.sleep(args.poll_interval)
    evidence["resources"]["after_eviction_poll"] = resource_snapshot()
    check("victim_evicted_under_pressure", evicted_state == "EVICTED")
    check("victim_genuine_upstream_eviction", genuine_eviction_ok(
        evicted_state, eviction_cause,
        len(initial_eviction_logs.get(args.victim, [])), len(post_eviction_logs))
        and pressure["ok"] and pressure_state in READY)
    check("victim_eviction_cause_evidence", cause_proves_pressure(eviction_cause))
    check("victim_eviction_strict_state_and_cause", eviction_state_ok(evicted_state, eviction_cause))
    cause_is_new = bool(eviction_cause) and (
        eviction_cause != initial_causes.get(args.victim)
        or (eviction_marker is not None and eviction_marker != initial_markers.get(args.victim))
        or len(post_eviction_logs) > len(initial_eviction_logs.get(args.victim, [])))
    evidence["eviction_cause_evidence"] = {
        "initial_cause": initial_causes.get(args.victim),
        "initial_transition_marker": initial_markers.get(args.victim),
        "initial_eviction_log_count": len(initial_eviction_logs.get(args.victim, [])),
        "post_pressure_cause": eviction_cause,
        "post_pressure_transition_marker": eviction_marker,
        "post_pressure_eviction_log_count": len(post_eviction_logs),
        "post_pressure_eviction_log_marker": post_eviction_logs[-1] if post_eviction_logs else None,
        "upstream_state_note": "LlamaRack v1.0.3 exposes UNLOADED after genuine eviction, with manager log evicted for resource pressure. It exposes no EVICTED state.",
    }
    check("victim_eviction_cause_new_transition", cause_is_new)
    vram_points = [evidence["resources"].get(name, {}).get("vram_used_mib")
                   for name in ("before", "victim_ready", "active_before_pressure",
                                "after_pressure", "after_eviction_poll")]
    check("vram_evidence_recorded", all(isinstance(value, int) for value in vram_points))

    reload_started = time.monotonic()
    reload_result = client.chat(args.victim, "Reply with the single word: reloaded")
    evidence["timing"]["victim_reload_seconds"] = time.monotonic() - reload_started
    event("victim_reload", public_result(reload_result))
    reload_state, status_result = client.instance_state(args.victim)
    event("victim_state_after_reload", {"state": reload_state, "request": status_result})
    evidence["resources"]["after_reload"] = resource_snapshot()
    check("victim_reload_ready", reload_result["ok"] and reload_state in READY)
    return finish(0)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prove LlamaRack resource-pressure eviction safely.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--victim", required=True)
    parser.add_argument("--pressure", required=True)
    parser.add_argument("--status-url-template", default=os.environ.get("LLAMARACK_INSTANCE_STATUS_URL_TEMPLATE", ""))
    parser.add_argument("--stop-url-template", default=os.environ.get("LLAMARACK_INSTANCE_STOP_URL_TEMPLATE", ""))
    parser.add_argument("--inference-key-env", default="LLAMARACK_INFERENCE_API_KEY")
    parser.add_argument("--management-key-env", default="LLAMARACK_MANAGEMENT_API_KEY")
    parser.add_argument("--output", default="pressure-eviction-evidence.json")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--eviction-timeout", type=float, default=60)
    parser.add_argument("--poll-interval", type=float, default=1)
    parser.add_argument("--active-lead-seconds", type=float, default=1)
    parser.add_argument("--active-max-tokens", type=int, default=512)
    parser.add_argument("--victim-priority", type=int, required=True)
    parser.add_argument("--pressure-priority", type=int, required=True)
    parser.add_argument("--vram-budget-mib", type=int)
    parser.add_argument("--victim-vram-mib", type=int)
    parser.add_argument("--pressure-vram-mib", type=int)
    parser.add_argument("--capacity-instances", type=int)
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
