#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pressure_eviction import validate_private_url

PLACEHOLDER = re.compile(
    r"^(fleet|worker|instance|model|placeholder|verify|test|default|local)"
    r"[-_]?([a-z]|\d+)?$")
PARAMS = re.compile(r"(\d+(?:\.\d+)?)\s*([bBmM])\b")
SAFE_STATES = {"UNLOADED"}


def slugify(value):
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return re.sub(r"-+", "-", text)


def is_placeholder_slug(slug):
    return bool(PLACEHOLDER.match(slugify(slug)))


def extract_params(*values):
    for value in values:
        if not value:
            continue
        match = PARAMS.search(str(value))
        if match:
            return match.group(1) + match.group(2).upper()
    return None


def metadata_value(details, key):
    if not isinstance(details, dict):
        return None
    for item in details.get("metadata") or []:
        if isinstance(item, dict) and item.get("key") == key:
            return item.get("value")
    return None


def model_facts(model, details=None):
    details = details if isinstance(details, dict) else {}
    architecture = (details.get("architecture")
                    or metadata_value(details, "general.architecture"))
    params = (metadata_value(details, "general.size_label")
              or extract_params(model.get("name"), model.get("gguf_path")))
    return {
        "model_id": model.get("id"),
        "model_slug": model.get("slug"),
        "model_name": model.get("name"),
        "model_file": model.get("gguf_path"),
        "architecture": architecture,
        "quantization": model.get("quantization"),
        "params": str(params).upper() if params else None,
        "trained_context": details.get("detected_context_length")
        or model.get("context_length"),
    }


def base_slug(facts, context, parallel, devices, gpu_mode):
    base = slugify(facts.get("model_name") or facts.get("model_slug")
                   or facts.get("model_file"))
    if not base:
        raise ValueError("model name, slug, or file is required for identity")
    tokens = base.split("-")
    architecture = slugify(facts.get("architecture"))
    if architecture and architecture not in tokens and not any(
            token.startswith(architecture) for token in tokens):
        base = architecture + "-" + base
        tokens = base.split("-")
    params = slugify(facts.get("params"))
    if params and params not in tokens and not any(
            token.startswith(params) or params.startswith(token)
            for token in tokens if any(c.isdigit() for c in token)):
        base = base + "-" + params
    quant = slugify(facts.get("quantization"))
    if quant and quant not in base:
        base = base + "-" + quant
    device_part = "-".join(slugify(d) for d in sorted(devices)) if devices else slugify(
        gpu_mode or "auto")
    parts = [base]
    if context:
        parts.append("ctx" + str(int(context)))
    if parallel:
        parts.append("p" + str(int(parallel)))
    if device_part:
        parts.append(device_part)
    return "-".join(parts)


def identity_for(model, instance, options=None, details=None, replica=1):
    options = options if isinstance(options, dict) else {}
    facts = model_facts(model, details)
    context = options.get("ctx-size") or options.get("ctx_size") \
        or model.get("context_length")
    parallel = options.get("parallel") or 1
    devices = instance.get("gpu_devices") or []
    if isinstance(devices, str):
        devices = [d for d in re.split(r"[,\s]+", devices) if d]
    base = base_slug(facts, context, parallel, devices,
                     instance.get("gpu_mode"))
    slug = base + "-r" + str(int(replica))
    device_label = ", ".join(sorted(devices)) if devices else (
        instance.get("gpu_mode") or "auto")
    display = "%s (ctx %s, parallel %s, %s, replica %s)" % (
        facts.get("model_name") or facts.get("model_slug"), context,
        parallel, device_label, replica)
    return {
        **facts,
        "instance_id": instance.get("id"),
        "old_slug": instance.get("slug"),
        "old_name": instance.get("name"),
        "slug": slug,
        "display_name": display,
        "context": int(context) if context else None,
        "parallel": int(parallel),
        "devices": list(devices),
        "gpu_mode": instance.get("gpu_mode"),
        "replica": int(replica),
        "base_slug": base,
    }


def plan_identities(models, instances, options_by_id=None, details_by_id=None):
    options_by_id = options_by_id or {}
    details_by_id = details_by_id or {}
    by_model = {m.get("id"): m for m in models}
    drafts = []
    for instance in instances:
        model = by_model.get(instance.get("model_id"))
        if model is None:
            raise ValueError("instance %s has unknown model_id" % instance.get("id"))
        draft = identity_for(model, instance,
                             options_by_id.get(instance.get("id")),
                             details_by_id.get(model.get("id")), replica=1)
        draft["_created"] = instance.get("created_at") or 0
        drafts.append(draft)
    groups = {}
    for draft in drafts:
        groups.setdefault(draft["base_slug"], []).append(draft)
    planned = []
    for base, group in groups.items():
        used = set()
        for draft in group:
            match = re.match(re.escape(base) + r"-r(\d+)$",
                             draft["old_slug"] or "")
            if match and not is_placeholder_slug(draft["old_slug"]):
                draft["replica"] = int(match.group(1))
                used.add(draft["replica"])
            else:
                draft["replica"] = None
        next_replica = max(used, default=0) + 1
        for draft in sorted(group, key=lambda d: (d["_created"], d["old_slug"] or "",
                                                  d["instance_id"] or "")):
            if draft["replica"] is None:
                while next_replica in used:
                    next_replica += 1
                draft["replica"] = next_replica
                used.add(next_replica)
                next_replica += 1
            draft["slug"] = base + "-r" + str(draft["replica"])
            draft["display_name"] = re.sub(
                r"replica \d+\)$", "replica %s)" % draft["replica"],
                draft["display_name"])
            draft.pop("_created", None)
            planned.append(draft)
    return sorted(planned, key=lambda d: d["slug"])


class Client:
    def __init__(self, base_url, timeout=15):
        self.base_url = validate_private_url(base_url, "base URL")
        self.timeout = timeout
        self.token = None

    def request(self, method, path, body=None, key=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        auth = key or self.token
        if auth:
            headers["Authorization"] = "Bearer " + auth
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"error": raw[:300]}
            return error.code, parsed

    def login(self, credentials):
        status, body = self.request("POST", "/api/v1/auth/login", credentials)
        if status != 200 or not body.get("access_token"):
            raise ValueError("management login failed with status %s" % status)
        self.token = body["access_token"]

    def get(self, path):
        status, body = self.request("GET", path)
        if status != 200:
            raise ValueError("GET %s failed with status %s" % (path, status))
        return body

    def live_plan(self):
        instances = self.get("/api/v1/instances")
        models = self.get("/api/v1/models")
        options = {}
        runtimes = {}
        for instance in instances:
            iid = urllib.parse.quote(str(instance["id"]), safe="")
            options[instance["id"]] = self.get(
                "/api/v1/instances/%s/options" % iid)
            runtimes[instance["id"]] = self.get(
                "/api/v1/instances/%s/runtime" % iid)
        details = {}
        for model in models:
            mid = urllib.parse.quote(str(model["id"]), safe="")
            details[model["id"]] = self.get("/api/v1/models/%s/details" % mid)
        plan = plan_identities(models, instances, options, details)
        for item in plan:
            item["runtime_state"] = runtimes[item["instance_id"]].get("state")
            item["options"] = options[item["instance_id"]]
        return instances, plan

    def rename(self, instance, slug, name, options=None):
        body = {k: v for k, v in instance.items() if k != "id"}
        body["slug"] = slug
        body["name"] = name
        if options is not None:
            body["options"] = dict(options)
        body["confirm_model_id_change"] = slug != instance.get("slug")
        body["restart_running"] = False
        iid = urllib.parse.quote(str(instance["id"]), safe="")
        status, result = self.request("PUT", "/api/v1/instances/%s" % iid, body)
        if status not in (200, 201, 204):
            raise ValueError("rename %s failed with status %s: %s" % (
                instance.get("slug"), status,
                result.get("error") if isinstance(result, dict) else result))
        if isinstance(result, dict) and result.get("slug") not in (None, slug):
            raise ValueError("rename %s returned slug %s" % (
                instance.get("slug"), result.get("slug")))
        if isinstance(result, dict) and result.get("name") not in (None, name):
            raise ValueError("rename %s returned name %s" % (
                instance.get("slug"), result.get("name")))
        return result


def load_credentials(args):
    if args.credentials_file:
        with open(args.credentials_file, encoding="utf-8") as handle:
            data = json.load(handle)
        return {"username": data["username"], "password": data["password"]}
    username = os.environ.get(args.username_env, "")
    password = os.environ.get(args.password_env, "")
    if not username or not password:
        raise ValueError("set %s and %s, or pass --credentials-file" % (
            args.username_env, args.password_env))
    return {"username": username, "password": password}


def require_inference_key(inference_key):
    if not inference_key or not str(inference_key).strip():
        raise ValueError(
            "inference API key is required before migration; set the "
            "inference key environment variable so authenticated "
            "GET /v1/models verification can run")
    return inference_key


def require_unloaded(changing):
    unsafe = [(item["old_slug"], item.get("runtime_state"))
              for item in changing
              if item.get("runtime_state") not in SAFE_STATES]
    if unsafe:
        raise ValueError(
            "refusing migration unless every Instance to rename is "
            "exactly UNLOADED: %s" % unsafe)


def verify_live(client, plan, inference_key):
    require_inference_key(inference_key)
    instances = {i["id"]: i for i in client.get("/api/v1/instances")}
    for item in plan:
        current = instances.get(item["instance_id"])
        if not current or current.get("slug") != item["slug"]:
            raise ValueError("slug verify failed for %s" % item["instance_id"])
        iid = urllib.parse.quote(str(item["instance_id"]), safe="")
        options = client.get("/api/v1/instances/%s/options" % iid)
        if options != item["options"]:
            raise ValueError("options changed for %s: %r != %r" % (
                item["slug"], options, item["options"]))
        if current.get("model_id") != item["model_id"]:
            raise ValueError("model changed for %s" % item["slug"])
    status, body = client.request("GET", "/v1/models", key=inference_key)
    if status in (401, 403):
        raise ValueError(
            "/v1/models verify failed: inference API key rejected "
            "with status %s" % status)
    ids = [d.get("id") for d in body.get("data", [])] \
        if isinstance(body, dict) else []
    if status != 200 or sorted(ids) != sorted(p["slug"] for p in plan):
        raise ValueError("/v1/models verify failed: status %s ids %r "
                         "expected %r" % (
                             status, ids,
                             sorted(p["slug"] for p in plan)))
    return True


def update_env_slug(path, mapping):
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    old_value = None
    changed = False
    for index, line in enumerate(lines):
        if line.startswith("LLAMARACK_INSTANCE_SLUG="):
            old_value = line.split("=", 1)[1].strip()
            if old_value in mapping:
                lines[index] = "LLAMARACK_INSTANCE_SLUG=" + mapping[old_value]
                changed = True
    if changed:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    return old_value


def peek_env_slug(path):
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("LLAMARACK_INSTANCE_SLUG="):
                return line.split("=", 1)[1].strip()
    return None


def write_record(path, record):
    if not path:
        return
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    directory = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(directory, ".%s.tmp" % os.path.basename(path))
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


RECOVERY = ("Unload every Instance in this record to exactly UNLOADED, "
            "then run: python3 scripts/model_identity.py rollback "
            "--record <this record file> with management credentials "
            "and the inference API key set. The record holds the "
            "original slug and name for every Instance UUID.")


def apply_plan(client, instances, plan, inference_key, env_file=None,
               record_path=None):
    require_inference_key(inference_key)
    changing = [p for p in plan if p["old_slug"] != p["slug"]]
    require_unloaded(changing)
    by_id = {i["id"]: i for i in instances}
    record = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "status": "planned",
        "phase": "planned",
        "base_url": client.base_url,
        "env_file": env_file,
        "env_old_slug": peek_env_slug(env_file),
        "instances": [{k: v for k, v in p.items()} for p in plan],
        "renamed": [],
        "recovery": RECOVERY,
    }
    write_record(record_path, record)
    renamed = []
    attempted = None
    try:
        for item in changing:
            attempted = item
            client.rename(by_id[item["instance_id"]], item["slug"],
                          item["display_name"], item.get("options"))
            renamed.append(item)
            record["status"] = "renaming"
            record["phase"] = "renamed"
            record["renamed"] = [p["slug"] for p in renamed]
            write_record(record_path, record)
        attempted = None
        record["phase"] = "verifying"
        write_record(record_path, record)
        verify_live(client, plan, inference_key)
        mapping = {p["old_slug"]: p["slug"] for p in plan}
        record["phase"] = "updating_env"
        write_record(record_path, record)
        update_env_slug(env_file, mapping)
        verify_live(client, plan, inference_key)
    except Exception as error:
        rollback_items = list(renamed)
        if attempted is not None and attempted not in rollback_items:
            rollback_items.append(attempted)
        rollback_errors = []
        for item in reversed(rollback_items):
            try:
                current = dict(by_id[item["instance_id"]])
                client.rename(current, item["old_slug"], item["old_name"],
                              item.get("options"))
            except Exception as rollback_error:
                rollback_errors.append("%s: %s" % (
                    item["slug"], rollback_error))
        if env_file:
            try:
                update_env_slug(
                    env_file,
                    {p["slug"]: p["old_slug"] for p in plan})
            except Exception as rollback_error:
                rollback_errors.append("env restore: %s" % rollback_error)
        record["error"] = str(error)
        record["rollback_errors"] = rollback_errors
        record["status"] = ("rollback_failed" if rollback_errors
                            else "rolled_back")
        record["phase"] = record["status"]
        try:
            write_record(record_path, record)
        except Exception as record_error:
            print("RECOVERY RECORD WRITE FAIL %s: %s" % (
                record_path, record_error), file=sys.stderr)
            print(json.dumps(record, indent=2, sort_keys=True),
                  file=sys.stderr)
        if rollback_errors:
            raise ValueError(
                "migration failed (%s) and rollback failed (%s); "
                "recovery record preserved at %s" % (
                    error, "; ".join(rollback_errors),
                    record_path or "the printed record")) from error
        raise
    record["status"] = "applied"
    record["phase"] = "applied"
    record["renamed"] = [p["slug"] for p in renamed]
    record["env_new_slug"] = peek_env_slug(env_file)
    write_record(record_path, record)
    return record


def rollback_record(client, record, inference_key, record_path=None):
    require_inference_key(inference_key)
    instances = {i["id"]: i for i in client.get("/api/v1/instances")}
    plan = []
    changing = []
    for item in record["instances"]:
        current = instances.get(item["instance_id"])
        if not current:
            raise ValueError("instance missing for rollback: %s"
                             % item["instance_id"])
        state = client.get("/api/v1/instances/%s/runtime" % urllib.parse.quote(
            str(item["instance_id"]), safe="")).get("state")
        restored = dict(item)
        restored["slug"] = item["old_slug"]
        restored["runtime_state"] = state
        plan.append(restored)
        if current.get("slug") != item["old_slug"]:
            changing.append(restored)
    require_unloaded(changing)
    record["status"] = "rollback_started"
    record["phase"] = "rollback_started"
    record.setdefault("recovery", RECOVERY)
    write_record(record_path, record)
    try:
        for item in record["instances"]:
            current = instances[item["instance_id"]]
            if current.get("slug") != item["old_slug"]:
                client.rename(current, item["old_slug"], item["old_name"],
                              item.get("options"))
        verify_live(client, plan, inference_key)
        if record.get("env_file") and record.get("env_old_slug"):
            update_env_slug(record["env_file"],
                            {p["slug"]: p["old_slug"]
                             for p in record["instances"]})
        verify_live(client, plan, inference_key)
    except Exception as error:
        record["status"] = "rollback_failed"
        record["phase"] = "rollback_failed"
        record["error"] = str(error)
        try:
            write_record(record_path, record)
        except Exception as record_error:
            print("RECOVERY RECORD WRITE FAIL %s: %s" % (
                record_path, record_error), file=sys.stderr)
            print(json.dumps(record, indent=2, sort_keys=True),
                  file=sys.stderr)
        raise
    record["status"] = "rolled_back"
    record["phase"] = "rolled_back"
    write_record(record_path, record)
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Derive meaningful LlamaRack Instance identity from live metadata.")
    parser.add_argument("command", choices=["plan", "apply", "rollback"])
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--credentials-file")
    parser.add_argument("--username-env", default="LLAMARACK_MANAGEMENT_USERNAME")
    parser.add_argument("--password-env", default="LLAMARACK_MANAGEMENT_PASSWORD")
    parser.add_argument("--inference-key-env", default="LLAMARACK_INFERENCE_API_KEY")
    parser.add_argument("--env-file")
    parser.add_argument("--record")
    parser.add_argument("--confirm-rename", action="store_true")
    args = parser.parse_args(argv)
    inference_key = os.environ.get(args.inference_key_env, "")
    if args.command in ("apply", "rollback"):
        require_inference_key(inference_key)
    client = Client(args.base_url)
    client.login(load_credentials(args))
    if args.command == "plan":
        _, plan = client.live_plan()
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    if args.command == "apply":
        if not args.confirm_rename:
            raise ValueError("apply requires --confirm-rename")
        if not args.record:
            raise ValueError("apply requires --record for rollback")
        instances, plan = client.live_plan()
        record = apply_plan(client, instances, plan, inference_key,
                            env_file=args.env_file,
                            record_path=args.record)
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0
    if not args.record:
        raise ValueError("rollback requires --record")
    with open(args.record, encoding="utf-8") as handle:
        record = json.load(handle)
    plan = rollback_record(client, record, inference_key,
                           record_path=args.record)
    print(json.dumps({"rolled_back": [p["slug"] for p in plan]}, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print("FAIL %s" % error, file=sys.stderr)
        raise SystemExit(1)
