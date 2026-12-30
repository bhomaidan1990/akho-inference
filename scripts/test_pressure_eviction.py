import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pressure_eviction


class Handler(BaseHTTPRequestHandler):
    victim_state = "UNLOADED"
    active_done = False
    pressure_seen = False
    reloaded = False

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
        if self.path == "/health":
            self.send_json({"status": "ok"})
        elif self.path == "/v1/models":
            self.send_json({"data": [{"id": "victim"}, {"id": "pressure"}]})
        elif self.path == "/api/instances/victim":
            if Handler.pressure_seen and Handler.active_done and not Handler.reloaded:
                Handler.victim_state = "UNLOADED"
            self.send_json({"slug": "victim", "runtime": {"state": Handler.victim_state}})
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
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
            self.wfile.write(b"data: [DONE]\n\n")
            Handler.active_done = True
            return
        if model == "victim":
            Handler.victim_state = "READY"
            if Handler.pressure_seen:
                Handler.reloaded = True
        if model == "pressure":
            Handler.pressure_seen = True
            while not Handler.active_done:
                time.sleep(0.01)
        self.send_json({"choices": [{"message": {"content": "ready"}}]})


class PressureEvictionTest(unittest.TestCase):
    def test_extract_state(self):
        payload = {"instances": [{"slug": "a", "runtime": {"state": "READY"}}]}
        self.assertEqual(pressure_eviction.extract_state(payload, "a"), "READY")

    def test_private_host_guard(self):
        self.assertTrue(pressure_eviction.is_private_host("127.0.0.1"))
        self.assertTrue(pressure_eviction.is_private_host("llamarack"))
        self.assertFalse(pressure_eviction.is_private_host("example.com"))

    def test_mock_eviction_flow(self):
        Handler.victim_state = "UNLOADED"
        Handler.active_done = False
        Handler.pressure_seen = False
        Handler.reloaded = False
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
                inference_key_env="TEST_INFERENCE_KEY",
                management_key_env="TEST_MANAGEMENT_KEY",
                timeout=10,
                eviction_timeout=5,
                poll_interval=0.01,
                active_lead_seconds=0.01,
                active_max_tokens=64,
                confirm_pressure=True,
                dry_run=False,
            )
            evidence, code = pressure_eviction.run(args)
            self.assertEqual(code, 0, evidence)
            self.assertEqual(evidence["result"], "PASS")
            self.assertNotIn("inference-test", json.dumps(evidence))
            self.assertNotIn("management-test", json.dumps(evidence))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
