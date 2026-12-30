import argparse, importlib.util, json, pathlib, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPEC = importlib.util.spec_from_file_location("benchmark_run", pathlib.Path(__file__).with_name("run.py"))
RUN = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(RUN)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != "Bearer test-key":
            self.send_response(401); self.end_headers(); return
        if body["model"] == "no-such-model-benchmark":
            self.send_response(404); self.end_headers(); return
        prompt = body["messages"][0]["content"]
        text = "context-ready" if "context-ready" in prompt else "alive" if "alive" in prompt else "interactive" if "interactive" in prompt else "bug"
        if body.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for part in ("b", "u", "g"):
                event = {"choices": [{"delta": {"content": part}}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n"); return
        data = json.dumps({"choices": [{"message": {"content": text}}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

class BenchmarkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/v1"
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
    def test_checks_and_stats(self):
        self.assertTrue(RUN.check({"expect_json_values": {"city": "Berlin", "temp": 21}},
                                  '{"city":"Berlin","temp":21}'))
        self.assertTrue(RUN.check({"expect_json_array": [8090, 8888]}, "[8090,8888]"))
        self.assertFalse(RUN.check({"expect_exact": "bug"}, "bug report"))
        result = RUN.stats([1, 2, 3, 4])
        self.assertEqual((result["count"], result["median"], result["p95"]), (4, 2.5, 4.0))
    def test_private_host_guard_and_ranges(self):
        for url in ("http://127.0.0.1:18888/v1", "http://10.0.0.2/v1", "http://local-swarm-mcp:8090/mcp", "https://[::1]/v1"):
            self.assertEqual(RUN.validate_base_url(url), url)
        for url in ("https://example.com/v1", "http://8.8.8.8/v1", "http://user:pass@127.0.0.1/v1", "http://127.0.0.1/v1?key=x"):
            with self.assertRaises(ValueError):
                RUN.validate_base_url(url)
        base = dict(base_url=self.base, repeats=1, concurrency=1, max_tokens=32,
                    temperature=0, timeout=10, context_tokens=0)
        RUN.validate_args(argparse.Namespace(**base))
        for field, value in (("repeats", 0), ("concurrency", 33), ("max_tokens", 0),
                             ("temperature", 3), ("timeout", 0), ("context_tokens", 10)):
            bad = dict(base); bad[field] = value
            with self.assertRaises(ValueError):
                RUN.validate_args(argparse.Namespace(**bad))
    def test_exact_correctness_no_substring_false_positives(self):
        self.assertFalse(RUN.check({"expect_contains": ["bug"]}, "debug"))
        self.assertFalse(RUN.check({"expect_contains": ["ann"]}, "annual"))
        self.assertFalse(RUN.check({"expect_json_values": {"temp": 21}}, '{"temp":21,"extra":1}'))
        self.assertFalse(RUN.check({"expect_json_values": {"temp": 21}}, '{"temp":true}'))
        self.assertFalse(RUN.check({"expect_json_array": [1, 2]}, '{"0":1,"1":2}'))
        self.assertFalse(RUN.check({"expect_json_keys": ["city"]}, '["city"]'))
        self.assertTrue(RUN.check({"expect_exact": "bug"}, "bug"))

    def test_mock_endpoint_probes(self):
        result = RUN.call(self.base, "mock-model", "test-key", "classify")
        self.assertEqual(result["text"], "bug")
        self.assertGreater(result["decode_tokens_per_second_wall"], 0)
        stream = RUN.stream_probe(self.base, "mock-model", "test-key", "classify")
        self.assertEqual(stream["chunks"], 3); self.assertIsNotNone(stream["ttft_seconds"])
        self.assertTrue(RUN.cancel_probe(self.base, "mock-model", "test-key")["recovery_ok"])
        self.assertTrue(RUN.context_probe(self.base, "mock-model", "test-key", 100)["ok"])
        errors = RUN.error_probe(self.base, "mock-model", "test-key")
        self.assertEqual((errors["bad_model"]["http_status"], errors["bad_auth"]["http_status"]), (404, 401))
        cases = [{"id": "classify", "kind": "classification", "prompt": "classify", "expect_exact": "bug"}]
        queue = RUN.concurrency_probe(self.base, "mock-model", "test-key", cases, 1)
        self.assertTrue(queue["rows"][0]["ok"])
        priority = RUN.priority_probe(self.base, "mock-model", "test-key")
        self.assertTrue(priority["interactive_ok"])
        self.assertTrue(priority["background_active_before_interactive"])
        self.assertFalse(priority["proves_scheduler_priority"])
    def test_summary_and_csv(self):
        rows = [{"case": "a", "kind": "classification", "phase": "cold", "repeat": 0, "ok": True,
                 "seconds": 2.0, "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                 "decode_tokens_per_second_wall": 1.0, "output_chars": 3},
                {"case": "a", "kind": "classification", "phase": "warm", "repeat": 1, "ok": True,
                 "seconds": 1.0, "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                 "decode_tokens_per_second_wall": 2.0, "output_chars": 3},
                {"case": "a", "kind": "classification", "phase": "warm", "repeat": 2, "ok": False,
                 "seconds": 4.0, "usage": {}, "error": "boom"}]
        summary = RUN.summarize(rows)
        self.assertEqual(summary["overall"]["failed"], 1)
        self.assertEqual(summary["overall"]["seconds"]["max"], 4.0)
        self.assertEqual(summary["overall"]["failed_seconds"]["median"], 4.0)
        self.assertTrue(summary["cold_first_caller_asserted"])
        self.assertFalse(summary["cold_first_verified"])
        self.assertEqual(summary["by_kind"]["classification"]["seconds"]["median"], 2.0)
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "rows.csv"; RUN.write_csv(path, rows)
            self.assertIn("decode_tokens_per_second_wall", path.read_text())

if __name__ == "__main__":
    unittest.main()
