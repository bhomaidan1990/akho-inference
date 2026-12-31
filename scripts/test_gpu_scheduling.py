import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import gpu_scheduling as gs
import pressure_eviction as pe

MIB = 1024 * 1024


def device(device_id, total=8192, used=0, index=0, endpoint="host-a"):
    return gs.GpuDevice(endpoint, device_id, total, used, index=index,
                        name="GPU " + device_id, backend="cuda")


def resident(slug, device_id, mib, priority, active=0, slots=2, endpoint="host-a",
             always_on=False, evictable=True, idle=60, context_capacity=4096,
             context_used=0):
    return gs.ResidentInstance(
        slug, endpoint, (device_id,), {device_id: mib}, priority, "READY",
        active, slots, context_capacity, context_used, always_on, evictable, idle)


def request(rid, slug, priority, mib=900, endpoint="host-a", **kwargs):
    return gs.AdmissionRequest(rid, slug, endpoint, priority, vram_mib=mib, **kwargs)


class DiscoveryTest(unittest.TestCase):
    def test_generic_multi_gpu_discovery_and_merge(self):
        nvidia = gs.parse_nvidia_smi(
            "0, GPU-aaa, Card A, 100, 8192, 0\n1, GPU-bbb, Card B, 200, 16384, 0\n"
            "2, GPU-ccc, Card C, 0, 24576, 0", "host-a")
        hardware = gs.parse_hardware_payload({"gpus": [
            {"id": "dev-a", "index": 0, "name": "Card A", "backend": "cuda",
             "total_bytes": 8192 * MIB, "used_bytes": 100 * MIB, "free_bytes": 8092 * MIB},
            {"id": "dev-b", "index": 1, "name": "Card B", "backend": "cuda",
             "total_bytes": 16384 * MIB, "used_bytes": 200 * MIB, "free_bytes": 16184 * MIB},
            {"id": "dev-c", "index": 2, "name": "Card C", "backend": "cuda",
             "total_bytes": 24576 * MIB, "used_bytes": 0, "free_bytes": 24576 * MIB},
        ]}, "host-a")
        merged = gs.merge_discovery(nvidia, hardware)
        self.assertEqual([d.device_id for d in merged], ["dev-a", "dev-b", "dev-c"])
        self.assertEqual([d.uuid for d in merged], ["GPU-aaa", "GPU-bbb", "GPU-ccc"])
        self.assertEqual(merged[1].total_mib, 16384)

    def test_discovery_mismatch_fails_closed(self):
        nvidia = gs.parse_nvidia_smi("0, GPU-aaa, Card A, 0, 8192, 0", "host-a")
        hardware = gs.parse_hardware_payload({"gpus": [
            {"id": "dev-a", "index": 0, "total_bytes": 8192 * MIB, "used_bytes": 0},
            {"id": "dev-b", "index": 1, "total_bytes": 8192 * MIB, "used_bytes": 0},
        ]}, "host-a")
        with self.assertRaises(ValueError):
            gs.merge_discovery(nvidia, hardware)
        with self.assertRaises(ValueError):
            gs.parse_hardware_payload({"gpus": []}, "host-a")
        with self.assertRaises(ValueError):
            device("dev-a", total=100, used=101).validate()
        with self.assertRaises(ValueError):
            gs.GpuDevice("host-a", "dev-a", 8192, 100, free_mib=9000).validate()


class SchedulerTest(unittest.TestCase):
    def test_placement_best_fit_and_affinity_per_device(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=7500, index=0), device("dev-b", used=1000, index=1),
             device("dev-c", total=16384, used=1000, index=2)])
        decision = scheduler.decide(request("r1", "model-x", 10, mib=900))
        self.assertEqual(decision["decision"], "admit")
        self.assertEqual(decision["device_ids"], ["dev-b"])
        strict = scheduler.decide(request(
            "r2", "model-y", 10, mib=900, preferred_device_ids=("dev-a",),
            strict_affinity=True))
        self.assertEqual(strict["decision"], "queued")
        self.assertEqual(strict["queue_device_id"], "dev-a")
        fallback = scheduler.decide(request(
            "r3", "model-z", 10, mib=900, preferred_device_ids=("dev-a",)))
        self.assertEqual(fallback["decision"], "admit")
        self.assertEqual(fallback["device_ids"], ["dev-b"])

    def test_concurrent_agents_same_and_different_models_one_gpu(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=1800)],
            [resident("model-a", "dev-a", 900, 5, slots=3),
             resident("model-b", "dev-a", 900, 5, slots=2)])
        decisions = []
        for rid, slug in (("a1", "model-a"), ("a2", "model-a"), ("a3", "model-a"),
                          ("b1", "model-b"), ("b2", "model-b")):
            req = request(rid, slug, 5, context_tokens=1024)
            decision = scheduler.enqueue(req)
            decisions.append(decision)
            scheduler.admit(req, decision)
        self.assertTrue(all(d["decision"] == "admit_shared" for d in decisions))
        accounting = scheduler.accounting()[0]
        self.assertEqual(accounting["active_agents"], 5)
        self.assertEqual(accounting["residents"], ["model-a", "model-b"])
        overflow = scheduler.decide(request("a4", "model-a", 5, context_tokens=1024))
        self.assertEqual(overflow["decision"], "queued")
        self.assertEqual(overflow["reason"], "shared_instance_slots_full")
        scheduler.release("a1")
        again = scheduler.decide(request("a5", "model-a", 5, context_tokens=1024))
        self.assertEqual(again["decision"], "admit_shared")

    def test_shared_context_capacity_admission(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=900)],
            [resident("model-a", "dev-a", 900, 5, active=1, slots=4,
                      context_capacity=2048, context_used=1536)])
        decision = scheduler.decide(request("r1", "model-a", 5, context_tokens=1024))
        self.assertEqual(decision["decision"], "queued")
        self.assertEqual(decision["reason"], "shared_instance_context_full")
        fits = scheduler.decide(request("r2", "model-a", 5, context_tokens=512))
        self.assertEqual(fits["decision"], "admit_shared")

    def test_active_agents_never_unloaded_idle_low_priority_unloaded(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=1800)],
            [resident("filler", "dev-a", 900, 20, always_on=True, evictable=False),
             resident("victim", "dev-a", 900, 1, active=2)],
            budget_mib_by_device={("host-a", "dev-a"): 2400})
        active = scheduler.decide(request("p1", "pressure", 10,
                                          preferred_device_ids=("dev-a",),
                                          strict_affinity=True))
        self.assertEqual(active["decision"], "queued")
        self.assertEqual(active["reason"], "active_agents_protected")
        self.assertEqual(active["unload"], [])
        with self.assertRaises(ValueError):
            scheduler.apply_unload("host-a", "victim")
        scheduler.residents[("host-a", "victim")].active_agents = 0
        idle = scheduler.decide(request("p2", "pressure", 10,
                                        preferred_device_ids=("dev-a",),
                                        strict_affinity=True))
        self.assertEqual(idle["decision"], "admit_after_unload")
        self.assertEqual([u["slug"] for u in idle["unload"]], ["victim"])
        self.assertEqual(idle["unload"][0]["cause"], "akho_pressure_orchestration")
        self.assertEqual(idle["unload"][0]["expected_state"], "UNLOADED")
        self.assertFalse(idle["unload"][0]["upstream_eviction_claimed"])
        scheduler.apply_unload("host-a", "victim")
        after = scheduler.decide(request("p3", "pressure", 10,
                                         preferred_device_ids=("dev-a",),
                                         strict_affinity=True))
        self.assertEqual(after["decision"], "admit")
        self.assertEqual(scheduler.residents[("host-a", "filler")].state, "READY")

    def test_priority_queue_fairness_and_aging(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=8100)],
            [resident("busy", "dev-a", 8100, 20, active=1, always_on=True,
                      evictable=False)])
        low = request("low", "model-low", 1, group="team-low")
        high = request("high", "model-high", 10, group="team-high")
        scheduler.enqueue(low)
        decision = scheduler.enqueue(high)
        self.assertEqual(decision["queue_order"], ["high", "low"])
        self.assertEqual(decision["queue_position"], 1)
        # Aging: a long-waiting low priority request eventually passes a
        # newly arrived higher priority one, preventing starvation.
        scheduler.seq += 2000
        scheduler.queues[("host-a", "dev-a")].remove(high)
        fresh = request("fresh", "model-fresh", 10, group="team-high")
        scheduler.enqueue(fresh)
        ordered = [r.request_id for r in scheduler.ordered_queue(("host-a", "dev-a"))]
        self.assertEqual(ordered[0], "low")
        # Fairness: served groups lose score at equal priority.
        fair = gs.Scheduler([device("dev-a", used=8100)],
                            [resident("busy", "dev-a", 8100, 20, active=1,
                                      always_on=True, evictable=False)],
                            fairness_penalty=50)
        fair.served_by_group["greedy"] = 4
        fair.enqueue(request("g1", "model-g", 5, group="greedy"))
        fair.enqueue(request("o1", "model-o", 5, group="other"))
        ordered = [r.request_id for r in fair.ordered_queue(("host-a", "dev-a"))]
        self.assertEqual(ordered, ["o1", "g1"])

    def test_per_device_queue_isolation(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=8100, index=0), device("dev-b", used=0, index=1)],
            [resident("busy", "dev-a", 8100, 20, active=1, always_on=True,
                      evictable=False)])
        blocked = scheduler.enqueue(request(
            "blocked", "model-a", 10, preferred_device_ids=("dev-a",),
            strict_affinity=True))
        free = scheduler.enqueue(request(
            "free", "model-b", 1, preferred_device_ids=("dev-b",),
            strict_affinity=True))
        self.assertEqual(blocked["decision"], "queued")
        self.assertEqual(free["decision"], "admit")
        scheduler.admit(scheduler.leases.get("free") or request(
            "free", "model-b", 1), free)
        admitted = scheduler.process_queues()
        self.assertEqual(admitted, [])
        self.assertEqual(scheduler.accounting()[1]["active_agents"], 1)

    def test_multi_device_request_and_unload_union(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=1800, index=0), device("dev-b", used=1800, index=1)],
            [resident("victim-a", "dev-a", 900, 1),
             resident("keep-a", "dev-a", 900, 20, always_on=True, evictable=False),
             resident("victim-b", "dev-b", 900, 1),
             resident("keep-b", "dev-b", 900, 20, always_on=True, evictable=False)],
            default_budget_mib=2400)
        req = gs.AdmissionRequest(
            "big", "big-model", "host-a", 10,
            vram_mib_by_device={"dev-a": 900, "dev-b": 900})
        decision = scheduler.decide(req)
        self.assertEqual(decision["decision"], "admit_after_unload")
        self.assertEqual(decision["device_ids"], ["dev-a", "dev-b"])
        self.assertEqual(sorted(u["slug"] for u in decision["unload"]),
                         ["victim-a", "victim-b"])

    def test_spanning_victim_counts_on_every_gpu_and_strict_affinity(self):
        spanning = gs.ResidentInstance(
            "spanning", "host-a", ("dev-a", "dev-b"),
            {"dev-a": 900, "dev-b": 700}, 1, "READY", 0, 2, 4096, 0,
            False, True, 60)
        scheduler = gs.Scheduler(
            [device("dev-a", used=1800, index=0), device("dev-b", used=1600, index=1)],
            [spanning,
             resident("keep-a", "dev-a", 900, 20, always_on=True, evictable=False),
             resident("keep-b", "dev-b", 900, 20, always_on=True, evictable=False)],
            default_budget_mib=2400)
        decision = scheduler.decide(gs.AdmissionRequest(
            "big", "big-model", "host-a", 10,
            vram_mib_by_device={"dev-a": 900, "dev-b": 900}))
        self.assertEqual(decision["decision"], "admit_after_unload")
        self.assertEqual([u["slug"] for u in decision["unload"]], ["spanning"])
        self.assertEqual(decision["unload"][0]["freed_mib_by_device"],
                         {"dev-a": 900, "dev-b": 700})
        wrong = scheduler.decide(request(
            "affinity", "spanning", 10, preferred_device_ids=("dev-a",),
            strict_affinity=True))
        self.assertEqual(wrong["decision"], "queued")
        self.assertEqual(wrong["reason"], "resident_device_affinity_mismatch")
        exact = scheduler.decide(request(
            "affinity-exact", "spanning", 10,
            preferred_device_ids=("dev-a", "dev-b"), strict_affinity=True))
        self.assertEqual(exact["decision"], "admit_shared")
        allowed_wrong = scheduler.decide(request(
            "affinity-allowed", "spanning", 10, allowed_device_ids=("dev-b",)))
        self.assertEqual(allowed_wrong["reason"], "resident_device_affinity_mismatch")

    def test_unload_revalidates_eligibility_changes(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=900)], [resident("victim", "dev-a", 900, 1)])
        planned = scheduler.decide(request("p", "pressure", 10, mib=8100))
        self.assertEqual(planned["decision"], "admit_after_unload")
        for mutate in (
                lambda r: setattr(r, "priority", 10),
                lambda r: setattr(r, "evictable", False),
                lambda r: setattr(r, "always_on", True)):
            victim = scheduler.residents[("host-a", "victim")]
            victim.priority, victim.evictable, victim.always_on = 1, True, False
            mutate(victim)
            with self.assertRaises(ValueError):
                scheduler.apply_unload(
                    "host-a", "victim", request_priority=10, expected_priority=1,
                    expected_evictable=True, expected_always_on=False)
            self.assertEqual(victim.state, "READY")
        victim.priority, victim.evictable, victim.always_on = 1, True, False
        scheduler.apply_unload(
            "host-a", "victim", request_priority=10, expected_priority=1,
            expected_evictable=True, expected_always_on=False)
        self.assertEqual(victim.state, "UNLOADED")

    def test_duplicate_slug_scoped_by_endpoint(self):
        scheduler = gs.Scheduler(
            [device("dev-a", used=900, endpoint="host-a"),
             device("dev-a", used=900, endpoint="host-b")],
            [resident("same", "dev-a", 900, 1, endpoint="host-a"),
             resident("same", "dev-a", 900, 1, endpoint="host-b")],
            default_budget_mib=1200)
        decision = scheduler.decide(request(
            "p", "pressure", 10, endpoint="host-b",
            preferred_device_ids=("dev-a",), strict_affinity=True))
        self.assertEqual(decision["decision"], "admit_after_unload")
        self.assertEqual(decision["unload"][0]["endpoint_id"], "host-b")
        scheduler.apply_unload("host-b", "same", request_priority=10,
                               expected_priority=1, expected_evictable=True,
                               expected_always_on=False)
        self.assertEqual(scheduler.residents[("host-a", "same")].state, "READY")
        self.assertEqual(scheduler.residents[("host-b", "same")].state, "UNLOADED")
        shared = scheduler.decide(request("s", "same", 1, endpoint="host-a"))
        self.assertEqual(shared["decision"], "admit_shared")
        with self.assertRaises(ValueError):
            gs.Scheduler(
                [device("dev-a", used=1800)],
                [resident("same", "dev-a", 900, 1),
                 resident("same", "dev-a", 900, 1)])

    def test_live_priority_and_identity_fail_closed(self):
        valid = {"id": "victim-id", "slug": "victim", "priority": "low",
                 "runtime": {"instance_id": "victim-id", "state": "READY"}}
        self.assertTrue(gs._priority_matches(valid, 1))
        for detail in (
                {**valid, "priority": None},
                {k: v for k, v in valid.items() if k != "priority"},
                {**valid, "priority": "urgent"},
                {**valid, "priority": "normal"},
                {**valid, "priority": True},
                {**valid, "runtime": {**valid["runtime"], "priority": "high"}}):
            self.assertFalse(gs._priority_matches(detail, 1), detail)
        self.assertIsNotNone(pe.validate_instance_identity(valid, "victim"))
        for detail in (
                {**valid, "slug": "other"},
                {k: v for k, v in valid.items() if k != "slug"},
                {k: v for k, v in valid.items() if k != "id"},
                {**valid, "id": ""},
                {**valid, "instance_id": "other-id"},
                {k: v for k, v in valid.items() if k != "runtime"},
                {**valid, "runtime": {"state": "READY"}},
                {**valid, "runtime": {"instance_id": "other-id"}},
                {**valid, "runtime": {"instance_id": "victim-id", "slug": "other"}}):
            self.assertIsNone(pe.validate_instance_identity(detail, "victim"), detail)

    def test_invalid_state_and_vram_fail_closed(self):
        with self.assertRaises(ValueError):
            gs.Scheduler([device("dev-a", used=100)],
                         [resident("x", "dev-missing", 900, 1)])
        with self.assertRaises(ValueError):
            gs.Scheduler([device("dev-a", used=100)],
                         [resident("x", "dev-a", 900, 1)])
        with self.assertRaises(ValueError):
            request("r", "m", 1, mib=0).validate()
        with self.assertRaises(ValueError):
            request("r", "m", 1, mib=True).validate()
        scheduler = gs.Scheduler([device("dev-a")])
        with self.assertRaises(ValueError):
            scheduler.decide(request("r", "m", 1, preferred_device_ids=("nope",)))
        self.assertEqual(gs.classify_transition("UNLOADED", "manual stop",
                                                gs.AKHO_CAUSE),
                         "akho_requested_unload")
        self.assertEqual(gs.classify_transition("EVICTED", "resource pressure capacity",
                                                gs.AKHO_CAUSE),
                         "upstream_evicted")
        self.assertNotEqual(gs.classify_transition("UNLOADED", "resource pressure capacity"),
                            "upstream_evicted")
        self.assertEqual(gs.classify_transition(
            "UNLOADED", "evicted for resource pressure", new_eviction_log=True),
            "upstream_evicted")

    def test_benchmark_concurrency_above_one(self):
        result = gs.benchmark_concurrency(
            [device("dev-a", used=1800, index=0), device("dev-b", used=900, index=1)],
            [resident("model-a", "dev-a", 900, 5, slots=4),
             resident("model-b", "dev-a", 900, 5, slots=4),
             resident("model-c", "dev-b", 900, 5, slots=4)],
            [request(f"r{i}", slug, 5, context_tokens=512)
             for i, slug in enumerate(
                 ["model-a", "model-a", "model-b", "model-b", "model-c", "model-c"])])
        self.assertEqual(result["admitted_concurrent_agents"], 6)
        self.assertGreater(result["admitted_concurrent_agents"], 1)
        self.assertEqual(result["queued"], 0)
        self.assertEqual([row["active_agents"] for row in result["accounting"]], [4, 2])


class Handler(BaseHTTPRequestHandler):
    states = {}
    causes = {}
    markers = {}
    hits = []
    stop_fails = False
    stale_cause = False
    cleanup_final_state = None
    placements = {"filler": "dev-a", "victim": "dev-a", "pressure": "dev-a"}

    def log_message(self, *args):
        pass

    def send_json(self, payload, status=200):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        Handler.hits.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "https://8.8.8.8/api/v1/instances/victim")
            self.end_headers()
            return
        if self.path == "/health":
            self.send_json({"status": "ok"})
        elif self.path == "/gateway":
            raw = b"<html>gateway</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/v1/models":
            self.send_json({"data": [{"id": s} for s in ("filler", "victim", "pressure")]})
        elif self.path == "/api/v1/hardware":
            self.send_json({"gpus": [
                {"id": "dev-a", "index": 0, "name": "Card A", "backend": "cuda",
                 "total_bytes": 8192 * MIB, "used_bytes": 0, "free_bytes": 8192 * MIB},
                {"id": "dev-b", "index": 1, "name": "Card B", "backend": "cuda",
                 "total_bytes": 8192 * MIB, "used_bytes": 0, "free_bytes": 8192 * MIB},
            ]})
        elif self.path.startswith("/api/v1/instances/"):
            parts = self.path.split("/")
            slug = parts[4]
            if len(parts) > 5 and parts[5] == "runtime":
                state = Handler.states[slug]
                self.send_json({
                    "instance_id": slug + "-id", "state": state,
                    "gpu_devices": [Handler.placements[slug]] if state == "READY" else [],
                    "last_transition_reason": Handler.causes.get(slug),
                    "transition_id": Handler.markers.get(slug, 1)})
            else:
                self.send_json({
                    "id": slug + "-id", "slug": slug,
                    "gpu_devices": [Handler.placements[slug]],
                    "gpu_mode": "manual",
                    "eviction_enabled": slug != "filler",
                    "always_on": slug == "filler",
                    "priority": {"filler": "high", "victim": "low",
                                 "pressure": "normal"}[slug]})
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path.startswith("/api/v1/instances/") and self.path.endswith("/stop"):
            slug = self.path.split("/")[4]
            if Handler.stop_fails and slug == "victim":
                self.send_json({"error": "stop failed"}, 500)
                return
            Handler.states[slug] = Handler.cleanup_final_state or "UNLOADED"
            if not Handler.stale_cause:
                Handler.causes[slug] = "manual stop"
                Handler.markers[slug] = Handler.markers.get(slug, 1) + 1
            self.send_response(204)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for index in range(6):
                chunk = {"choices": [{"delta": {"content": str(index)}}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
                time.sleep(0.05)
            self.wfile.write(b"data: [DONE]\n\n")
            Handler.states[model] = "READY"
            return
        Handler.states[model] = "READY"
        self.send_json({"choices": [{"message": {"content": "ready"}}]})


class LiveMockTest(unittest.TestCase):
    def reset(self):
        Handler.states = {"filler": "UNLOADED", "victim": "UNLOADED",
                          "pressure": "UNLOADED"}
        Handler.causes = {}
        Handler.markers = {}
        Handler.hits = []
        Handler.stop_fails = False
        Handler.stale_cause = False
        Handler.cleanup_final_state = None

    def run_mock(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        os.environ["TEST_INFERENCE_KEY"] = "inference-test"
        os.environ["TEST_MANAGEMENT_KEY"] = "management-test"
        base = "http://127.0.0.1:%d" % server.server_port
        args = SimpleNamespace(
            base_url=base, endpoint_id="host-a", filler="filler", victim="victim",
            pressure="pressure", status_url_template="", stop_url_template="",
            hardware_url="", gateway_url=base + "/gateway",
            inference_key_env="TEST_INFERENCE_KEY",
            management_key_env="TEST_MANAGEMENT_KEY", timeout=10,
            eviction_timeout=2, poll_interval=0.01, active_max_tokens=64,
            filler_priority=20, victim_priority=1, pressure_priority=10,
            filler_vram_mib=900, victim_vram_mib=900, pressure_vram_mib=900,
            budget_mib=2400, reserve_mib=0, parallel_slots=2, context_tokens=1024,
            confirm_pressure=True, dry_run=False)
        original = gs.resource_snapshot_devices

        def fake_snapshot(endpoint_id="local"):
            used_a = 7 + 900 * sum(1 for s in Handler.states.values() if s == "READY")
            return [gs.GpuDevice(endpoint_id, "nvidia:0", 8192, used_a, index=0,
                                 name="Card A", backend="cuda", uuid="GPU-aaa"),
                    gs.GpuDevice(endpoint_id, "nvidia:1", 8192, 7, index=1,
                                 name="Card B", backend="cuda", uuid="GPU-bbb")]

        gs.resource_snapshot_devices = fake_snapshot
        try:
            return gs.run_live(args)
        finally:
            gs.resource_snapshot_devices = original
            server.shutdown()
            server.server_close()

    def test_mock_orchestration_flow(self):
        self.reset()
        evidence, code = self.run_mock()
        self.assertEqual(code, 0, json.dumps(evidence, indent=2))
        self.assertEqual(evidence["result"], "PASS")
        self.assertEqual(evidence["target_device_id"], "dev-a")
        self.assertEqual(len(evidence["devices_discovered"]), 2)
        self.assertEqual(evidence["akho_unload_evidence"]["classification"],
                         "akho_requested_unload")
        self.assertEqual(evidence["akho_unload_evidence"]["requested_cause"],
                         "akho_pressure_orchestration")
        self.assertFalse(evidence["upstream_eviction"]["proven"])
        for name in ("concurrent_agents_per_gpu_above_one",
                     "pressure_queued_never_unloads_active",
                     "admission_after_idle_unload_plan",
                     "unload_frees_vram_on_target_device",
                     "pressure_concurrent_agents_succeed",
                     "victim_reload_queued_no_priority_inversion",
                     "victim_reload_ready", "cleanup_exact_initial_states",
                     "gateway_untouched_200"):
            self.assertEqual(evidence["checks"][name], "PASS", name)
        self.assertEqual(Handler.states,
                         {"filler": "UNLOADED", "victim": "UNLOADED",
                          "pressure": "UNLOADED"})
        self.assertNotIn("inference-test", json.dumps(evidence))
        self.assertNotIn("management-test", json.dumps(evidence))

    def test_mock_unload_failure_fails_closed(self):
        self.reset()
        Handler.stop_fails = True
        evidence, code = self.run_mock()
        self.assertEqual(code, 1)
        self.assertEqual(evidence["checks"]["unload_request_accepted"], "FAIL")
        self.assertEqual(evidence["checks"]["victim_unloaded_exact_state"], "FAIL")

    def test_mock_stale_cause_fails(self):
        self.reset()
        Handler.causes["victim"] = "manual stop"
        Handler.markers["victim"] = 7
        Handler.stale_cause = True
        evidence, code = self.run_mock()
        self.assertEqual(code, 1)
        self.assertEqual(evidence["checks"]["unload_cause_not_stale"], "FAIL")

    def test_mock_cleanup_exact_state(self):
        self.reset()
        Handler.cleanup_final_state = "STOPPED"
        evidence, code = self.run_mock()
        self.assertEqual(code, 1)
        self.assertEqual(evidence["checks"]["cleanup_exact_initial_states"], "FAIL")

    def test_stalled_stream_timeout_cancel_cleanup(self):
        class StallHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
                self.wfile.flush()
                time.sleep(30)
        server = ThreadingHTTPServer(("127.0.0.1", 0), StallHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        holder = {}
        result = {}
        first = threading.Event()
        client = pe.Client(f"http://127.0.0.1:{server.server_port}", "k", "m", "", 10)
        thread = threading.Thread(
            target=lambda: result.update(client.chat(
                "victim", "stall", stream=True,
                on_first_chunk=lambda seconds: first.set(),
                response_holder=holder)), daemon=True)
        try:
            thread.start()
            self.assertTrue(first.wait(timeout=5))
            thread.join(timeout=0.2)
            self.assertTrue(thread.is_alive())
            self.assertTrue(pe.cancel_thread(thread, holder, grace_seconds=5))
            self.assertFalse(thread.is_alive())
            self.assertFalse(result.get("ok"))
            self.assertFalse(result.get("done_seen"))
        finally:
            server.shutdown()
            server.server_close()

    def test_redirects_never_followed_with_credentials(self):
        self.reset()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = gs.OrchestrationClient(
                f"http://127.0.0.1:{server.server_port}", "inference-test",
                "management-test",
                f"http://127.0.0.1:{server.server_port}/api/v1/instances/{{slug}}", 5)
            result = client.request(
                "GET", f"http://127.0.0.1:{server.server_port}/redirect",
                "management-test")
            self.assertEqual(result["status"], 302)
            self.assertFalse(result["ok"])
            self.assertEqual(len(Handler.hits), 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
