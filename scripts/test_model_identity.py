import json
import os
import tempfile
import unittest
from unittest import mock

import model_identity as mi


MODEL = {
    "id": "model-1",
    "slug": "lfm2-5-1-2b-instruct-q4-k-m",
    "name": "LFM2.5 1.2B Instruct Q4_K_M",
    "gguf_path": "LFM2.5-1.2B-Instruct-Q4_K_M.gguf",
    "quantization": "Q4_K_M",
    "context_length": 32768,
}
DETAILS = {
    "architecture": "lfm2",
    "detected_context_length": 128000,
    "metadata": [{"key": "general.size_label", "value": "1.2B"}],
}
OPTIONS = {"ctx-size": "32768", "parallel": "1", "n-gpu-layers": "999"}


def instance(iid, slug, created=1):
    return {
        "id": iid, "slug": slug, "name": slug, "model_id": "model-1",
        "enabled": True, "autoload_enabled": True, "always_on": False,
        "priority": "normal", "eviction_enabled": True,
        "idle_unload_seconds": 600, "max_pending_requests": 4,
        "gpu_mode": "manual", "gpu_devices": ["CUDA0"],
        "request_log_mode": "metadata", "created_at": created,
    }


class IdentityTest(unittest.TestCase):
    def test_placeholder_detection(self):
        for slug in ("fleet-a", "fleet-b", "worker-1", "instance2", "model"):
            self.assertTrue(mi.is_placeholder_slug(slug), slug)
        self.assertFalse(mi.is_placeholder_slug(
            "lfm2-5-1-2b-instruct-q4-k-m-ctx32768-p1-cuda0-r1"))

    def test_duplicate_same_model_distinguishable(self):
        plan = mi.plan_identities(
            [MODEL],
            [instance("b-id", "fleet-b", 2), instance("a-id", "fleet-a", 1)],
            {"a-id": OPTIONS, "b-id": OPTIONS},
            {"model-1": DETAILS})
        self.assertEqual([p["slug"] for p in plan], [
            "lfm2-5-1-2b-instruct-q4-k-m-ctx32768-p1-cuda0-r1",
            "lfm2-5-1-2b-instruct-q4-k-m-ctx32768-p1-cuda0-r2",
        ])
        self.assertEqual(plan[0]["architecture"], "lfm2")
        self.assertEqual(plan[0]["params"], "1.2B")
        self.assertEqual(plan[0]["quantization"], "Q4_K_M")
        self.assertEqual(plan[0]["context"], 32768)
        self.assertEqual(plan[0]["trained_context"], 128000)
        self.assertIn("replica 1", plan[0]["display_name"])
        self.assertIn("replica 2", plan[1]["display_name"])

    def test_existing_replica_not_renumbered_or_reused(self):
        base = "lfm2-5-1-2b-instruct-q4-k-m-ctx32768-p1-cuda0"
        plan = mi.plan_identities(
            [MODEL],
            [instance("b-id", base + "-r2", 1),
             instance("c-id", "fleet-c", 2)],
            {"b-id": OPTIONS, "c-id": OPTIONS},
            {"model-1": DETAILS})
        by_id = {p["instance_id"]: p["slug"] for p in plan}
        self.assertEqual(by_id["b-id"], base + "-r2")
        self.assertEqual(by_id["c-id"], base + "-r3")

    def test_generic_other_model_and_device(self):
        model = {"id": "m2", "slug": "qwen-x", "name": "Qwen X 7B",
                 "gguf_path": "qwen-x-7b-q8_0.gguf",
                 "quantization": "Q8_0", "context_length": 8192}
        inst = instance("x-id", "fleet-a")
        inst["model_id"] = "m2"
        inst["gpu_devices"] = ["CUDA1", "CUDA0"]
        plan = mi.plan_identities(
            [model], [inst],
            {"x-id": {"ctx-size": "8192", "parallel": "4"}},
            {"m2": {"architecture": "qwen3", "metadata": []}})
        self.assertEqual(
            plan[0]["slug"],
            "qwen3-qwen-x-7b-q8-0-ctx8192-p4-cuda0-cuda1-r1")

    def test_rename_body_confirms_model_id_change(self):
        client = mi.Client("http://127.0.0.1:8888")
        seen = {}
        def fake_request(method, path, body=None, key=None):
            seen.update(method=method, path=path, body=body)
            return 200, {"slug": body["slug"], "name": body["name"]}
        client.request = fake_request
        client.rename(instance("a-id", "fleet-a"),
                      "example-model-ctx32768-p1-cuda0-r1",
                      "Example Model (ctx 32768, parallel 1, CUDA0, replica 1)",
                      OPTIONS)
        self.assertNotIn("id", seen["body"])
        self.assertTrue(seen["body"]["confirm_model_id_change"])
        self.assertFalse(seen["body"]["restart_running"])
        self.assertEqual(seen["body"]["options"], OPTIONS)

    def test_apply_refuses_loaded_instance(self):
        class FakeClient:
            base_url = "http://127.0.0.1:8888"
            def rename(self, *args):
                raise AssertionError("rename must not run")
        plan = mi.plan_identities(
            [MODEL], [instance("a-id", "fleet-a")],
            {"a-id": OPTIONS}, {"model-1": DETAILS})
        plan[0]["runtime_state"] = "READY"
        plan[0]["options"] = OPTIONS
        with self.assertRaises(ValueError):
            mi.apply_plan(FakeClient(), [instance("a-id", "fleet-a")], plan, "inference-key")

    def test_apply_rename_verify_and_rollback_shape(self):
        instances = [instance("a-id", "fleet-a", 1),
                     instance("b-id", "fleet-b", 2)]
        plan = mi.plan_identities(
            [MODEL], instances,
            {"a-id": OPTIONS, "b-id": OPTIONS}, {"model-1": DETAILS})
        for item in plan:
            item["runtime_state"] = "UNLOADED"
            item["options"] = OPTIONS

        class FakeClient:
            base_url = "http://127.0.0.1:8888"
            def __init__(self):
                self.state = {i["id"]: dict(i) for i in instances}
            def rename(self, inst, slug, name, options=None):
                self.state[inst["id"]]["slug"] = slug
                self.state[inst["id"]]["name"] = name
                return dict(self.state[inst["id"]])
            def get(self, path):
                if path == "/api/v1/instances":
                    return [dict(v) for v in self.state.values()]
                if path.endswith("/options"):
                    return dict(OPTIONS)
                if path.endswith("/runtime"):
                    return {"state": "UNLOADED"}
                raise AssertionError(path)
            def request(self, method, path, body=None, key=None):
                ids = [v["slug"] for v in self.state.values()]
                return 200, {"data": [{"id": i} for i in ids]}

        client = FakeClient()
        record = mi.apply_plan(client, instances, plan, "inference-key")
        self.assertEqual(sorted(v["slug"] for v in client.state.values()),
                         sorted(p["slug"] for p in plan))
        self.assertEqual(record["renamed"], [p["slug"] for p in plan])
        mi.rollback_record(client, record, "inference-key")
        self.assertEqual(sorted(v["slug"] for v in client.state.values()),
                         ["fleet-a", "fleet-b"])


def make_plan(state="UNLOADED"):
    instances = [instance("a-id", "fleet-a", 1),
                 instance("b-id", "fleet-b", 2)]
    plan = mi.plan_identities(
        [MODEL], instances,
        {"a-id": OPTIONS, "b-id": OPTIONS}, {"model-1": DETAILS})
    for item in plan:
        item["runtime_state"] = state
        item["options"] = OPTIONS
    return instances, plan


class FakeClient:
    base_url = "http://127.0.0.1:8888"

    def __init__(self, instances, public_ids=None, public_status=200,
                 state="UNLOADED", fail_rename_back=False,
                 record_path=None):
        self.state = {i["id"]: dict(i) for i in instances}
        self.public_ids = public_ids
        self.public_status = public_status
        self.runtime_state = state
        self.fail_rename_back = fail_rename_back
        self.record_path = record_path
        self.record_seen_at_rename = None
        self.renames = []

    def rename(self, inst, slug, name, options=None):
        if self.record_path and self.record_seen_at_rename is None:
            with open(self.record_path, encoding="utf-8") as handle:
                self.record_seen_at_rename = json.load(handle)
        if self.fail_rename_back and slug.startswith("fleet-"):
            raise ValueError("rename back refused")
        self.renames.append(slug)
        self.state[inst["id"]]["slug"] = slug
        self.state[inst["id"]]["name"] = name
        return dict(self.state[inst["id"]])

    def get(self, path):
        if path == "/api/v1/instances":
            return [dict(v) for v in self.state.values()]
        if path.endswith("/options"):
            return dict(OPTIONS)
        if path.endswith("/runtime"):
            return {"state": self.runtime_state}
        raise AssertionError(path)

    def request(self, method, path, body=None, key=None):
        self.assert_key = key
        if key != "inference-key":
            return 401, {"error": "invalid key"}
        if self.public_status != 200:
            return self.public_status, {"error": "rejected"}
        ids = self.public_ids
        if ids is None:
            ids = [v["slug"] for v in self.state.values()]
        return 200, {"data": [{"id": i} for i in ids]}


class MigrationSafetyTest(unittest.TestCase):
    def test_apply_rejects_non_unloaded_states(self):
        for state in ("STOPPED", "IDLE", "READY", "LOADING", "UNKNOWN",
                      "", None):
            instances, plan = make_plan(state)
            client = FakeClient(instances, state=state)
            with self.assertRaises(ValueError, msg=repr(state)):
                mi.apply_plan(client, instances, plan, "inference-key")
            self.assertEqual(client.renames, [], repr(state))

    def test_rollback_rejects_non_unloaded_states(self):
        for state in ("STOPPED", "IDLE", "READY", "UNKNOWN", None):
            instances, plan = make_plan()
            client = FakeClient(instances)
            record = mi.apply_plan(client, instances, plan,
                                   "inference-key")
            client.runtime_state = state
            client.renames.clear()
            with self.assertRaises(ValueError, msg=repr(state)):
                mi.rollback_record(client, record, "inference-key")
            self.assertEqual(client.renames, [], repr(state))

    def test_missing_key_rejected_before_mutation(self):
        instances, plan = make_plan()
        client = FakeClient(instances)
        for key in ("", None, "  "):
            with self.assertRaises(ValueError):
                mi.apply_plan(client, instances, plan, key)
            with self.assertRaises(ValueError):
                mi.verify_live(client, plan, key)
        self.assertEqual(client.renames, [])
        record = mi.apply_plan(client, instances, plan, "inference-key")
        client.renames.clear()
        with self.assertRaises(ValueError):
            mi.rollback_record(client, record, "")
        self.assertEqual(client.renames, [])

    def test_record_persisted_before_rename_and_applied(self):
        instances, plan = make_plan()
        with tempfile.TemporaryDirectory() as folder:
            record_path = os.path.join(folder, "migration.json")
            env_path = os.path.join(folder, ".env")
            with open(env_path, "w", encoding="utf-8") as handle:
                handle.write("LLAMARACK_INSTANCE_SLUG=fleet-a\n")
            client = FakeClient(instances, record_path=record_path)
            record = mi.apply_plan(client, instances, plan,
                                   "inference-key", env_file=env_path,
                                   record_path=record_path)
            seen = client.record_seen_at_rename
            self.assertEqual(seen["status"], "planned")
            self.assertEqual(seen["env_old_slug"], "fleet-a")
            self.assertEqual(
                sorted(i["old_slug"] for i in seen["instances"]),
                ["fleet-a", "fleet-b"])
            self.assertEqual(
                sorted(i["slug"] for i in seen["instances"]),
                sorted(p["slug"] for p in plan))
            self.assertEqual(record["status"], "applied")
            with open(record_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["status"], "applied")
            with open(env_path, encoding="utf-8") as handle:
                self.assertIn(plan[0]["slug"], handle.read())

    def test_invalid_key_and_wrong_ids_roll_back(self):
        for kwargs in ({"public_status": 401},
                       {"public_ids": ["wrong-model-id"]}):
            instances, plan = make_plan()
            with tempfile.TemporaryDirectory() as folder:
                record_path = os.path.join(folder, "migration.json")
                env_path = os.path.join(folder, ".env")
                with open(env_path, "w", encoding="utf-8") as handle:
                    handle.write("LLAMARACK_INSTANCE_SLUG=fleet-a\n")
                client = FakeClient(instances, **kwargs)
                with self.assertRaises(ValueError):
                    mi.apply_plan(client, instances, plan,
                                  "inference-key", env_file=env_path,
                                  record_path=record_path)
                self.assertEqual(
                    sorted(v["slug"] for v in client.state.values()),
                    ["fleet-a", "fleet-b"])
                with open(record_path, encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.assertEqual(saved["status"], "rolled_back")
                self.assertTrue(saved["error"])
                with open(env_path, encoding="utf-8") as handle:
                    self.assertIn("fleet-a", handle.read())

    def test_env_failure_rolls_back_server(self):
        instances, plan = make_plan()
        with tempfile.TemporaryDirectory() as folder:
            record_path = os.path.join(folder, "migration.json")
            env_path = os.path.join(folder, ".env")
            with open(env_path, "w", encoding="utf-8") as handle:
                handle.write("LLAMARACK_INSTANCE_SLUG=fleet-a\n")
            client = FakeClient(instances)
            real_update = mi.update_env_slug
            calls = []

            def flaky(path, mapping):
                calls.append(path)
                if len(calls) == 1:
                    raise OSError("env write failed")
                return real_update(path, mapping)

            with mock.patch.object(mi, "update_env_slug", flaky):
                with self.assertRaises(OSError):
                    mi.apply_plan(client, instances, plan,
                                  "inference-key", env_file=env_path,
                                  record_path=record_path)
            self.assertEqual(
                sorted(v["slug"] for v in client.state.values()),
                ["fleet-a", "fleet-b"])
            with open(record_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["status"],
                                 "rolled_back")

    def test_rollback_failure_preserves_recovery_record(self):
        instances, plan = make_plan()
        with tempfile.TemporaryDirectory() as folder:
            record_path = os.path.join(folder, "migration.json")
            client = FakeClient(instances,
                                public_ids=["wrong-model-id"],
                                fail_rename_back=True)
            with self.assertRaises(ValueError) as raised:
                mi.apply_plan(client, instances, plan, "inference-key",
                              record_path=record_path)
            self.assertIn("recovery record preserved",
                          str(raised.exception))
            with open(record_path, encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertEqual(saved["status"], "rollback_failed")
            self.assertTrue(saved["rollback_errors"])
            self.assertIn("rollback", saved["recovery"])
            self.assertEqual(
                sorted(i["old_slug"] for i in saved["instances"]),
                ["fleet-a", "fleet-b"])

    def test_rollback_record_updates_status(self):
        instances, plan = make_plan()
        with tempfile.TemporaryDirectory() as folder:
            record_path = os.path.join(folder, "migration.json")
            client = FakeClient(instances)
            record = mi.apply_plan(client, instances, plan,
                                   "inference-key",
                                   record_path=record_path)
            mi.rollback_record(client, record, "inference-key",
                               record_path=record_path)
            with open(record_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["status"],
                                 "rolled_back")
            self.assertEqual(
                sorted(v["slug"] for v in client.state.values()),
                ["fleet-a", "fleet-b"])


if __name__ == "__main__":
    unittest.main()
