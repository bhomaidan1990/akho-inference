import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pressure_eviction


class Handler(BaseHTTPRequestHandler):
    hits = []
    victim_state = "UNLOADED"
    pressure_state = "UNLOADED"
    active_done = False
    pressure_seen = False
    reloaded = False
    omit_done = False
    cleanup_final_state = None
    initial_cause = None
    stale_cause = False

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
        if self.path in ("/redirect-public", "/redirect-private", "/redirect-downgrade"):
            target = {"/redirect-public": "https://8.8.8.8/api/instances/victim",
                      "/redirect-private": f"http://127.0.0.1:{self.server.server_port}/target",
                      "/redirect-downgrade": "http://127.0.0.1:9/api/instances/victim"}[self.path]
            self.send_response(302); self.send_header("Location", target); self.end_headers(); return
        if self.path == "/health":
            self.send_json({"status": "ok"})
        elif self.path == "/v1/models":
            self.send_json({"data": [{"id": "victim"}, {"id": "pressure"}]})
        elif self.path in ("/api/instances/victim", "/api/instances/pressure"):
            slug = self.path.rsplit("/", 1)[1]
            self.send_json({"id": slug + "-id", "slug": slug})
        elif self.path in ("/api/instances/victim/logs", "/api/instances/pressure/logs"):
            slug = self.path.split("/")[3]
            lines = []
            if slug == "victim" and Handler.pressure_seen and Handler.active_done and not Handler.stale_cause:
                lines = ["[manager]\t2026-12-31T00:00:00Z\tevicted for resource pressure"]
            self.send_json({"lines": lines})
        elif self.path in ("/api/instances/victim/runtime", "/api/instances/pressure/runtime"):
            slug = self.path.split("/")[3]
            if slug == "victim" and Handler.pressure_seen and Handler.active_done and not Handler.reloaded:
                Handler.victim_state = "EVICTED"
            state = Handler.victim_state if slug == "victim" else Handler.pressure_state
            cause = "resource pressure capacity" if slug == "victim" and state == "EVICTED" else Handler.initial_cause
            marker = 1 if Handler.stale_cause or state != "EVICTED" else 2
            self.send_json({"instance_id": slug + "-id", "state": state, "eviction_reason": cause,
                            "transition_id": marker})
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path in ("/api/instances/victim/stop", "/api/instances/pressure/stop"):
            slug = self.path.split("/")[3]
            final = Handler.cleanup_final_state or "UNLOADED"
            if slug == "victim":
                Handler.victim_state = final
            else:
                Handler.pressure_state = final
            self.send_json({"slug": slug, "state": "UNLOADED"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model")
        if model == "victim" and body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for index in range(5):
                chunk = {"choices": [{"delta": {"content": str(index)}}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
                time.sleep(0.05)
            if not Handler.omit_done:
                self.wfile.write(b"data: [DONE]\n\n")
            Handler.active_done = True
            return
        if model == "victim":
            Handler.victim_state = "READY"
            if Handler.pressure_seen:
                Handler.reloaded = True
        if model == "pressure":
            if not Handler.active_done:
                self.send_json({"error": "active victim protected"}, 503)
                return
            Handler.pressure_seen = True
            Handler.pressure_state = "READY"
        self.send_json({"choices": [{"message": {"content": "ready"}}]})


class PressureEvictionTest(unittest.TestCase):
    def test_extract_state(self):
        payload = {"instances": [{"slug": "a", "runtime": {"state": "READY"}},
                                 {"slug": "b", "runtime": {"state": "UNLOADED"}}]}
        self.assertEqual(pressure_eviction.extract_state(payload, "a"), "READY")
        self.assertIsNone(pressure_eviction.extract_state(payload, "missing"))
        self.assertIsNone(pressure_eviction.extract_state({"state": "READY"}, "a"))
        self.assertFalse(pressure_eviction.cause_proves_pressure("idle timeout"))
        self.assertFalse(pressure_eviction.cause_proves_pressure("manual stop for capacity"))
        self.assertTrue(pressure_eviction.cause_proves_pressure("VRAM pressure"))
        self.assertFalse(pressure_eviction.eviction_state_ok("UNLOADED", "resource pressure capacity"))
        self.assertFalse(pressure_eviction.eviction_state_ok("IDLE", "resource pressure capacity"))
        self.assertFalse(pressure_eviction.eviction_state_ok("EVICTED", "idle timeout"))
        self.assertTrue(pressure_eviction.eviction_state_ok("EVICTED", "resource pressure capacity"))
        self.assertEqual(len(pressure_eviction.eviction_log_markers(
            ["noise", "[manager]\t2026-12-31T00:00:00Z\tevicted for resource pressure",
             "evicted for resource pressure now"])), 1)
        self.assertTrue(pressure_eviction.genuine_eviction_ok(
            "UNLOADED", "evicted for resource pressure", 0, 1))
        self.assertFalse(pressure_eviction.genuine_eviction_ok(
            "UNLOADED", "evicted for resource pressure", 1, 1))
        self.assertFalse(pressure_eviction.genuine_eviction_ok(
            "UNLOADED", None, 0, 1))
        self.assertIsNone(pressure_eviction.extract_state({"model": "a", "state": "READY"}, "a"))
        self.assertIsNone(pressure_eviction.extract_state(
            {"instances": [{"slug": "a", "state": "READY"}, {"slug": "a", "state": "EVICTED"}]}, "a"))
        valid = {"id": "a-id", "slug": "a",
                 "runtime": {"instance_id": "a-id", "state": "READY"}}
        self.assertIsNotNone(pressure_eviction.validate_instance_identity(valid, "a"))
        for payload in (
                {"slug": "a", "runtime": {"instance_id": "a-id"}},
                {"id": "a-id", "runtime": {"instance_id": "a-id"}},
                {"id": "a-id", "slug": "a"},
                {"id": "a-id", "slug": "a", "runtime": {}},
                {"id": "a-id", "slug": "a", "runtime": {"instance_id": "b-id"}}):
            self.assertIsNone(
                pressure_eviction.validate_instance_identity(payload, "a"), payload)

    def test_private_host_guard(self):
        self.assertTrue(pressure_eviction.is_private_host("127.0.0.1"))
        self.assertTrue(pressure_eviction.is_private_host("llamarack"))
        self.assertFalse(pressure_eviction.is_private_host("example.com"))
        with self.assertRaises(ValueError):
            pressure_eviction.validate_private_url("https://example.com/api/{slug}", "status", True)
        with self.assertRaises(ValueError):
            pressure_eviction.validate_private_url("http://127.0.0.1/api/{slug}?x=1", "status", True)

    def test_redirects_never_followed_with_credentials(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            client = pressure_eviction.Client(
                f"http://127.0.0.1:{server.server_port}", "inference-test", "management-test",
                f"http://127.0.0.1:{server.server_port}/api/instances/{{slug}}", 5)
            for path in ("/redirect-public", "/redirect-private", "/redirect-downgrade"):
                Handler.hits.clear()
                result = client.request("GET", f"http://127.0.0.1:{server.server_port}{path}", "management-test")
                self.assertEqual(result["status"], 302)
                self.assertFalse(result["ok"])
                self.assertEqual(len(Handler.hits), 1)
                self.assertNotIn("/target", [hit for hit, _ in Handler.hits])
        finally:
            server.shutdown(); server.server_close()
    def test_mock_eviction_flow(self):
        Handler.victim_state = "UNLOADED"
        Handler.pressure_state = "UNLOADED"
        Handler.active_done = False
        Handler.pressure_seen = False
        Handler.reloaded = False
        Handler.omit_done = False
        Handler.cleanup_final_state = None
        Handler.initial_cause = None
        Handler.stale_cause = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        os.environ["TEST_INFERENCE_KEY"] = "inference-test"
        os.environ["TEST_MANAGEMENT_KEY"] = "management-test"
        try:
            args = SimpleNamespace(
                base_url="http://127.0.0.1:%d" % server.server_port,
                victim="victim",
                pressure="pressure",
                status_url_template="http://127.0.0.1:%d/api/instances/{slug}" % server.server_port,
                stop_url_template="http://127.0.0.1:%d/api/instances/{slug}/stop" % server.server_port,
                inference_key_env="TEST_INFERENCE_KEY",
                management_key_env="TEST_MANAGEMENT_KEY",
                timeout=10,
                eviction_timeout=5,
                poll_interval=0.01,
                active_lead_seconds=0.01,
                active_max_tokens=64,
                victim_priority=1,
                pressure_priority=10,
                vram_budget_mib=1024,
                victim_vram_mib=900,
                pressure_vram_mib=900,
                capacity_instances=None,
                confirm_pressure=True,
                dry_run=False,
            )
            original_snapshot = pressure_eviction.resource_snapshot
            pressure_eviction.resource_snapshot = lambda: {"gpu": "mock", "vram_used_mib": 900,
                "vram_total_mib": 8192, "utilization_percent": 10}
            try:
                evidence, code = pressure_eviction.run(args)
            finally:
                pressure_eviction.resource_snapshot = original_snapshot
            self.assertEqual(code, 0, evidence)
            self.assertEqual(evidence["result"], "PASS")
            self.assertNotIn("inference-test", json.dumps(evidence))
            self.assertNotIn("management-test", json.dumps(evidence))
            self.assertEqual(evidence["checks"]["active_first_chunk_before_pressure"], "PASS")
            self.assertEqual(evidence["checks"]["victim_not_evicted_while_active"], "PASS")
            self.assertEqual(evidence["checks"]["victim_eviction_cause_new_transition"], "PASS")
            self.assertEqual(evidence["checks"]["victim_eviction_cause_evidence"], "PASS")
            self.assertEqual(evidence["checks"]["cleanup_restore_state"], "PASS")
            self.assertEqual(Handler.victim_state, "UNLOADED")
            self.assertEqual(Handler.pressure_state, "UNLOADED")
            self.assertIn("after_eviction_poll", evidence["resources"])
            self.assertEqual(evidence["checks"]["victim_eviction_strict_state_and_cause"], "PASS")
            self.assertEqual(evidence["checks"]["victim_genuine_upstream_eviction"], "PASS")
            self.assertEqual(evidence["checks"]["vram_evidence_recorded"], "PASS")
            self.assertEqual(evidence["checks"]["pressure_instance_ready_exact_slug"], "PASS")
            self.assertIn("eviction_observed_after_pressure_seconds", evidence["timing"])
            self.assertIn("victim_reload_seconds", evidence["timing"])
        finally:
            server.shutdown()
            server.server_close()


    def run_mock(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        os.environ["TEST_INFERENCE_KEY"] = "inference-test"
        os.environ["TEST_MANAGEMENT_KEY"] = "management-test"
        args = SimpleNamespace(
            base_url="http://127.0.0.1:%d" % server.server_port, victim="victim", pressure="pressure",
            status_url_template="http://127.0.0.1:%d/api/instances/{slug}" % server.server_port,
            stop_url_template="http://127.0.0.1:%d/api/instances/{slug}/stop" % server.server_port,
            inference_key_env="TEST_INFERENCE_KEY", management_key_env="TEST_MANAGEMENT_KEY",
            timeout=10, eviction_timeout=2, poll_interval=0.01, active_lead_seconds=0.01,
            active_max_tokens=64, victim_priority=1, pressure_priority=10,
            vram_budget_mib=1024, victim_vram_mib=900, pressure_vram_mib=900,
            capacity_instances=1, confirm_pressure=True, dry_run=False)
        original = pressure_eviction.resource_snapshot
        pressure_eviction.resource_snapshot = lambda: {"gpu": "mock", "vram_used_mib": 900,
            "vram_total_mib": 8192, "utilization_percent": 10}
        try:
            return pressure_eviction.run(args)
        finally:
            pressure_eviction.resource_snapshot = original
            server.shutdown(); server.server_close()

    def reset_handler(self):
        Handler.victim_state = "UNLOADED"; Handler.pressure_state = "UNLOADED"
        Handler.active_done = False; Handler.pressure_seen = False; Handler.reloaded = False
        Handler.omit_done = False; Handler.cleanup_final_state = None
        Handler.initial_cause = None; Handler.stale_cause = False

    def test_premature_sse_eof_fails(self):
        self.reset_handler(); Handler.omit_done = True
        evidence, code = self.run_mock()
        self.assertEqual(code, 1)
        self.assertEqual(evidence["checks"]["active_request_protected"], "FAIL")

    def test_cleanup_exact_initial_state(self):
        for final in ("STOPPED", "IDLE", "EVICTED"):
            self.reset_handler(); Handler.cleanup_final_state = final
            evidence, code = self.run_mock()
            self.assertEqual(code, 1, final)
            self.assertEqual(evidence["checks"]["cleanup_restore_state"], "FAIL", final)

    def test_stale_cause_fails_new_transition(self):
        self.reset_handler(); Handler.initial_cause = "resource pressure capacity"; Handler.stale_cause = True
        evidence, code = self.run_mock()
        self.assertEqual(code, 1)
        self.assertEqual(evidence["checks"]["victim_eviction_cause_new_transition"], "FAIL")

    def test_vram_validation_before_network(self):
        base = dict(base_url="http://127.0.0.1:1", victim="v", pressure="p",
                    status_url_template="http://127.0.0.1:1/{slug}", stop_url_template="",
                    timeout=1, eviction_timeout=1, poll_interval=1, active_lead_seconds=0,
                    active_max_tokens=1, victim_priority=1, pressure_priority=2,
                    capacity_instances=1)
        for budget, victim, pressure in ((None,900,900),(0,900,900),(-1,900,900),
                                         (1024,None,900),(1024,0,900),(1024,900,None),
                                         (1024,900,0),(1024,900.5,900),(1024,True,900)):
            args = SimpleNamespace(**base, vram_budget_mib=budget,
                                   victim_vram_mib=victim, pressure_vram_mib=pressure)
            with self.assertRaises(ValueError):
                pressure_eviction.validate_config(args)


if __name__ == "__main__":
    unittest.main()
