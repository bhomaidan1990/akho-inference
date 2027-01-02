import argparse, csv, hashlib, importlib.util, json, os, pathlib, re, sys, tempfile, threading, time, unittest, urllib.error
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPEC = importlib.util.spec_from_file_location("benchmark_run", pathlib.Path(__file__).with_name("run.py"))
RUN = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(RUN)

class Handler(BaseHTTPRequestHandler):
    hits = []
    def log_message(self, *args):
        pass
    def do_POST(self):
        Handler.hits.append((self.path, self.headers.get("Authorization")))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["model"] in ("redirect-public", "redirect-private", "redirect-downgrade"):
            target = {"redirect-public": "https://8.8.8.8/v1/chat/completions",
                      "redirect-private": f"http://127.0.0.1:{self.server.server_port}/target",
                      "redirect-downgrade": "http://127.0.0.1:9/v1/chat/completions"}[body["model"]]
            self.send_response(302); self.send_header("Location", target); self.end_headers(); return
        if self.headers.get("Authorization") != "Bearer test-key":
            self.send_response(401); self.end_headers(); return
        if body["model"] == "no-such-model-benchmark":
            self.send_response(404); self.end_headers(); return
        prompt = body["messages"][0]["content"]
        needle = re.search(r"special marker code (needle-[0-9a-f]+)", prompt)
        text = needle.group(1) if needle else "alive" if "alive" in prompt else "interactive" if "interactive" in prompt else "bug"
        if body.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n')
            self.wfile.write(b'data: {"choices":[{"delta":{"content":""}}]}\n\n')
            time.sleep(0.05)
            if body["model"] == "stream-error":
                self.wfile.write(b'data: {"error":{"message":"boom"}}\n\n')
            for part in ("b", "u", "g"):
                event = {"choices": [{"delta": {"content": part}}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n"); return
        prompt_tokens = max(10, len(prompt.split()))
        data = json.dumps({"choices": [{"message": {"content": text}}],
                           "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 2,
                                     "total_tokens": prompt_tokens + 2}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


class CancelFixtureHandler(BaseHTTPRequestHandler):
    record = {}
    def log_message(self, *args):
        pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not body.get("stream"):
            data = json.dumps({"choices": [{"message": {"content": "alive"}}],
                               "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        CancelFixtureHandler.record = {"request_id": "cancel-fixture-1", "started_at": time.time(),
                                       "completed_normally": True}
        self.send_response(200); self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Request-Id", "cancel-fixture-1"); self.end_headers()
        try:
            for index in range(200):
                event = {"choices": [{"delta": {"content": f"{index} " + "x" * 8192}}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode()); self.wfile.flush()
                time.sleep(0.01)
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            CancelFixtureHandler.record.update(
                {"stopped_at": time.time(), "stop_reason": "client_disconnect",
                 "tokens_generated_after_stop": 0, "completed_normally": False})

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
                    temperature=0, timeout=10, context_tokens=0,
                    mode="qualification", artifact_sha256="a" * 64,
                    warm_p95_latency_budget_seconds=5.0)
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

    def test_label_case_and_summary_word_order(self):
        # Classification prompts name labels without a case requirement, so a
        # capitalized one-word label passes and extra words still fail.
        self.assertTrue(RUN.check({"expect_exact_ci": "bug"}, "Bug"))
        self.assertTrue(RUN.check({"expect_exact_ci": "high"}, "High"))
        self.assertFalse(RUN.check({"expect_exact_ci": "bug"}, "bug report"))
        self.assertFalse(RUN.check({"expect_exact_ci": "bug"}, "feature"))
        # Exact checks stay case-sensitive where case is the task itself.
        self.assertFalse(RUN.check({"expect_exact": "LOCAL INFERENCE WORKS"},
                                   "local inference works"))
        # Summarization checks require key facts, not one word order.
        log_case = {"expect_regex": r"(?is)(?=.*\bmodel\b)(?=.*\bloaded\b)(?=.*\bno errors\b)"}
        self.assertTrue(RUN.check(log_case,
            "The service started and loaded the model in 4 seconds, with no errors."))
        self.assertFalse(RUN.check(log_case, "The service started with no errors."))
        err_case = {"expect_regex": r"(?is)(?=.*\bdisk\b)(?=.*\bfull\b)(?=.*\bfail\w*\b)"}
        self.assertTrue(RUN.check(err_case,
            "The deployment failed due to a full disk."))
        self.assertFalse(RUN.check(err_case, "The deployment failed."))
        # The shipped prompt set uses the corrected checks.
        prompts = {c["id"]: c for c in json.loads(
            (pathlib.Path(__file__).parent / "prompts.json").read_text())}
        self.assertEqual(prompts["classify"].get("expect_exact_ci"), "bug")
        self.assertEqual(prompts["classify-risk"].get("expect_exact_ci"), "high")
        self.assertTrue(RUN.check(prompts["summarize-log"],
            "The service successfully started and loaded the model within 4 "
            "seconds. The system achieved an 80% cache hit rate with no errors."))
        self.assertTrue(RUN.check(prompts["summarize-errors"],
            "The deployment failed due to a full disk, but the build and "
            "tests were successful."))

    def test_evidence_hashes_recorded(self):
        prompts = pathlib.Path(__file__).parent / "prompts.json"
        self.assertEqual(RUN.file_sha256(prompts),
                         hashlib.sha256(prompts.read_bytes()).hexdigest())
        self.assertEqual(RUN.validate_artifact_sha256("a" * 64), "a" * 64)
        self.assertIsNone(RUN.validate_artifact_sha256(None))
        with self.assertRaises(ValueError):
            RUN.validate_artifact_sha256(None, required=True)
        for bad in ("xyz", "A" * 64, "a" * 63):
            with self.assertRaises(ValueError):
                RUN.validate_artifact_sha256(bad)

    def test_mock_endpoint_probes(self):
        result = RUN.call(self.base, "mock-model", "test-key", "classify")
        self.assertEqual(result["text"], "bug")
        self.assertGreater(result["decode_tokens_per_second_wall"], 0)
        stream = RUN.stream_probe(self.base, "mock-model", "test-key", "classify")
        self.assertEqual((stream["chunks"], stream["empty_chunks"]), (3, 2))
        self.assertGreaterEqual(stream["ttft_seconds"], 0.04); self.assertTrue(stream["ok"])
        bad_stream = RUN.stream_probe(self.base, "stream-error", "test-key", "classify")
        self.assertFalse(bad_stream["ok"]); self.assertEqual(bad_stream["error_events"], 1)
        cancel = RUN.cancel_probe(self.base, "mock-model", "test-key")
        self.assertTrue(cancel["ok"]); self.assertTrue(cancel["client_stream_closed"])
        self.assertFalse(cancel["server_stop_verified"]); self.assertGreaterEqual(cancel["content_chunks_before_cancel"], 3)
        self.assertTrue(RUN.context_probe(self.base, "mock-model", "test-key", 500)["ok"])
        errors = RUN.error_probe(self.base, "mock-model", "test-key")
        self.assertTrue(errors["ok"])
        self.assertFalse(RUN.expected_error_ok("bad_model", 500))
        self.assertFalse(RUN.expected_error_ok("bad_auth", 302))
        self.assertFalse(RUN.expected_error_ok("bad_auth", 404))
        self.assertEqual((errors["bad_model"]["http_status"], errors["bad_auth"]["http_status"]), (404, 401))
        cases = [{"id": "classify", "kind": "classification", "prompt": "classify", "expect_exact": "bug"}]
        queue = RUN.concurrency_probe(self.base, "mock-model", "test-key", cases, 1)
        self.assertTrue(queue["rows"][0]["ok"])
        priority = RUN.priority_probe(self.base, "mock-model", "test-key")
        self.assertTrue(priority["interactive_ok"])
        self.assertTrue(priority["background_active_before_interactive"])
        self.assertFalse(priority["proves_scheduler_priority"])
    def test_redirects_never_followed_with_credentials(self):
        for model in ("redirect-public", "redirect-private", "redirect-downgrade"):
            Handler.hits.clear()
            with self.assertRaises(urllib.error.HTTPError) as raised:
                RUN.call(self.base, model, "test-key", "classify")
            self.assertEqual(raised.exception.code, 302)
            self.assertEqual(len(Handler.hits), 1)
            self.assertNotIn("/target", [path for path, _ in Handler.hits])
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

    def test_qualification_requires_artifact_before_requests(self):
        base = dict(base_url=self.base, repeats=1, concurrency=1, max_tokens=32,
                    temperature=0, timeout=10, context_tokens=0,
                    warm_p95_latency_budget_seconds=5.0)
        for mode, artifact in (("qualification", None),
                               ("qualification", "xyz"),
                               ("qualification", "A" * 64)):
            with self.assertRaises(ValueError):
                RUN.validate_args(argparse.Namespace(
                    mode=mode, artifact_sha256=artifact, **base))
        RUN.validate_args(argparse.Namespace(
            mode="qualification", artifact_sha256="a" * 64, **base))
        RUN.validate_args(argparse.Namespace(
            mode="exploratory", artifact_sha256=None, **base))
        with tempfile.TemporaryDirectory() as folder:
            prompts = pathlib.Path(folder) / "prompts.json"
            prompts.write_text(json.dumps([{"id": "classify", "kind": "classification",
                                            "prompt": "classify", "expect_exact": "bug"}]))
            out = pathlib.Path(folder) / "report.json"
            argv = ["run.py", "--base-url", self.base, "--model", "mock-model",
                    "--label", "gate", "--repeats", "1", "--out", str(out),
                    "--prompts", str(prompts), "--skip-probes",
                    "--context-tokens", "0"]
            Handler.hits.clear()
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(
                    os.environ, {"BENCHMARK_API_KEY": "test-key"}):
                with self.assertRaises(ValueError):
                    RUN.main()
            self.assertEqual(Handler.hits, [])
            self.assertFalse(out.exists())
            with mock.patch.object(sys, "argv", argv + ["--mode", "exploratory"]), \
                    mock.patch.dict(os.environ, {"BENCHMARK_API_KEY": "test-key"}):
                RUN.main()
            report = json.loads(out.read_text())
            self.assertEqual(report["mode"], "exploratory")
            self.assertFalse(report["qualification_evidence"])
            self.assertIsNone(report["config"]["artifact_sha256"])
            self.assertIsNone(report["rows"][0]["failure_class"])
            with mock.patch.object(sys, "argv", argv + ["--artifact-sha256", "b" * 64,
                    "--warm-p95-latency-budget-seconds", "5"]), \
                    mock.patch.dict(os.environ, {"BENCHMARK_API_KEY": "test-key"}):
                RUN.main()
            report = json.loads(out.read_text())
            self.assertEqual(report["mode"], "qualification")
            self.assertTrue(report["qualification_evidence"])
            self.assertEqual(report["config"]["artifact_sha256"], "b" * 64)
            self.assertEqual(report["config"]["warm_p95_latency_budget_seconds"], 5.0)
            self.assertEqual(report["gates"]["latency"]["status"], "NOT RUN")
            self.assertEqual(report["gates"]["scheduler_priority"]["status"], "NOT RUN")
            self.assertFalse(report["gates"]["scheduler_priority"]["proves_scheduler_priority"])
            matrix = report["gates"]["evidence_matrix"]
            self.assertEqual(matrix["status"], "NOT RUN")
            self.assertFalse(matrix["accepted_for_unattended_delegation"])
            self.assertFalse(report["accepted_for_unattended_delegation"])
            rows = {row["gate"]: row["status"] for row in matrix["rows"]}
            self.assertEqual(rows["varied_context_probe"], "NOT RUN")
            self.assertEqual(rows["prompt_repeats"], "NOT RUN")
            self.assertEqual(rows["server_side_stop"], "NOT RUN")

    def test_varied_context_probe_generation(self):
        prompt, needle, meta = RUN.context_prompt(4000)
        prompt2, needle2, _ = RUN.context_prompt(4000)
        self.assertEqual((prompt, needle), (prompt2, needle2))
        self.assertIn(needle, prompt)
        self.assertEqual(meta["probe_kind"], "varied-content-needle")
        self.assertGreater(meta["unique_record_ratio"], 0.95)
        self.assertGreater(meta["prompt_words"], 3900)
        self.assertLess(meta["prompt_words"], 4100)
        words = prompt.split()
        self.assertLess(words.count("context"), 5)
        self.assertLess(max(words.count(w) for w in set(words)) / len(words), 0.08)
        result = RUN.context_probe(self.base, "mock-model", "test-key", 500)
        self.assertTrue(result["ok"]); self.assertEqual(result["status"], "PASS")
        seeded, seeded_needle, seeded_meta = RUN.context_prompt(4000, seed="rerun-2027-01-02")
        self.assertNotEqual((seeded, seeded_needle), (prompt, needle))
        self.assertEqual(seeded_meta["seed"], "rerun-2027-01-02")
        self.assertEqual(len(seeded_meta["prompt_sha256"]), 64)
        self.assertGreaterEqual(seeded_meta["needle_record_ratio"], 0.2)
        self.assertLessEqual(seeded_meta["needle_record_ratio"], 0.9)
        with self.assertRaises(ValueError):
            RUN.context_prompt(10)
        with self.assertRaises(ValueError):
            RUN.context_prompt(4000, seed="")

    def test_latency_budget_fail_closed_and_gate(self):
        base = dict(base_url=self.base, repeats=1, concurrency=1, max_tokens=32,
                    temperature=0, timeout=10, context_tokens=0,
                    mode="qualification", artifact_sha256="a" * 64)
        with self.assertRaises(ValueError):
            RUN.validate_args(argparse.Namespace(**base))
        for bad in (0, -1, float("inf"), "5", True):
            with self.assertRaises(ValueError):
                RUN.validate_latency_budget(bad, required=True)
        RUN.validate_args(argparse.Namespace(
            **{**base, "mode": "exploratory", "artifact_sha256": None}))
        summary = {"warm": {"seconds": {"count": 24, "p95": 2.0, "median": 1.0, "max": 3.0}}}
        self.assertEqual(RUN.evaluate_latency_budget(summary, 2.0)["status"], "PASS")
        failed = RUN.evaluate_latency_budget(summary, 1.0)
        self.assertEqual((failed["status"], failed["failure_class"]), ("FAIL", "timeout"))
        self.assertEqual(RUN.evaluate_latency_budget(summary, None)["status"], "NOT RUN")
        self.assertEqual(RUN.evaluate_latency_budget({"warm": {"seconds": {}}}, 2.0)["status"], "NOT RUN")
        for bad_p95 in (-1, True, float("nan"), "2"):
            bad = {"warm": {"seconds": {"count": 24, "p95": bad_p95, "median": 1.0, "max": 3.0}}}
            self.assertEqual(RUN.evaluate_latency_budget(bad, 2.0)["status"], "NOT RUN")
        thin = {"warm": {"seconds": {"count": 1, "p95": 0.1, "median": 0.1, "max": 0.1}}}
        self.assertEqual(RUN.evaluate_latency_budget(thin, 2.0)["status"], "NOT RUN")

    def test_quality_gate_per_kind_and_scheduler_evidence(self):
        rows = []
        for kind, ok, failure in (("classification", False, "correctness"),
                                  ("structured-extraction", True, None),
                                  ("long-context", False, "context"),
                                  ("cancellation", True, None)):
            for repeat in range(5):
                rows.append({"case": kind, "kind": kind, "phase": "warm",
                             "repeat": repeat, "ok": ok, "seconds": 1.0,
                             "failure_class": failure})
        gate = RUN.quality_gate(RUN.summarize(rows))
        self.assertEqual(gate["status"], "FAIL")
        self.assertEqual(gate["by_kind"]["classification"]["status"], "FAIL")
        self.assertEqual(gate["by_kind"]["classification"]["failure_classes"], {"correctness": 5})
        self.assertEqual(gate["by_kind"]["long-context"]["failure_classes"], {"context": 5})
        self.assertIn("structured-extraction", gate["accepted_kinds"])
        self.assertIn("classification", gate["rejected_kinds"])
        malformed = {"overall": {"success_rate": 1.0}, "by_kind": {"classification": {"success_rate": 1.0, "passed": True, "total": 1}}}
        self.assertEqual(RUN.quality_gate(malformed)["status"], "FAIL")
        missing = RUN.verify_scheduler_priority_evidence(None)
        self.assertEqual(missing["status"], "NOT RUN")
        self.assertIn("backend_run_id", missing["missing_backend_evidence"])
        evidence = {"backend_run_id": "run-1", "background_request_id": "bg-1",
                    "interactive_request_id": "ui-1", "background_priority": 1,
                    "interactive_priority": 10, "background_enqueued_at": 1.0,
                    "background_admitted_at": 6.0, "interactive_enqueued_at": 3.0,
                    "interactive_admitted_at": 4.0, "background_completed_at": 9.0,
                    "interactive_completed_at": 5.0,
                    "scheduler_decision": "interactive admitted ahead of queued background"}
        verified = RUN.verify_scheduler_priority_evidence(evidence)
        self.assertEqual((verified["status"], verified["pattern"]), ("PASS", "queue_jump"))
        overlap = dict(evidence, background_admitted_at=2.0)
        self.assertEqual(RUN.verify_scheduler_priority_evidence(overlap)["status"], "FAIL")
        preempted = dict(overlap, background_preempted_at=3.5, background_resumed_at=5.5)
        verified = RUN.verify_scheduler_priority_evidence(preempted)
        self.assertEqual((verified["status"], verified["pattern"]), ("PASS", "preemption"))
        bad = dict(evidence, interactive_admitted_at=10.0)
        self.assertEqual(RUN.verify_scheduler_priority_evidence(bad)["status"], "FAIL")
        incomplete = dict(evidence); del incomplete["scheduler_decision"]
        self.assertEqual(RUN.verify_scheduler_priority_evidence(incomplete)["status"], "FAIL")


    def test_latency_budget_config_scheduler_journal_and_server_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            config = pathlib.Path(folder) / "budget.json"
            config.write_text(json.dumps({"warm_p95_latency_budget_seconds": 4.5,
                                          "declared_for": "example-deployment"}))
            value, provenance = RUN.resolve_latency_budget(None, str(config), required=True)
            self.assertEqual(value, 4.5)
            self.assertEqual(provenance["source"], "config")
            self.assertEqual(len(provenance["config_sha256"]), 64)
            RUN.validate_args(argparse.Namespace(
                base_url=self.base, repeats=3, concurrency=1, max_tokens=32,
                temperature=0, timeout=10, context_tokens=0, mode="qualification",
                artifact_sha256="a" * 64, warm_p95_latency_budget_seconds=None,
                latency_budget_config=str(config)))
            with self.assertRaises(ValueError):
                RUN.resolve_latency_budget(9.0, str(config), required=True)
            with self.assertRaises(ValueError):
                RUN.load_latency_budget_config(str(pathlib.Path(folder) / "missing.json"))
            for bad in ({"warm_p95_latency_budget_seconds": True, "declared_for": "x"},
                        {"warm_p95_latency_budget_seconds": 1},
                        {"declared_for": "x"},
                        {"warm_p95_latency_budget_seconds": 1, "declared_for": "x", "extra": 1}):
                config.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    RUN.load_latency_budget_config(str(config))
            journal = pathlib.Path(folder) / "journal.jsonl"
            events = [
                {"event": "enqueued", "role": "background", "request_id": "bg-1",
                 "backend_run_id": "run-1", "priority": 1, "at": "2027-01-02T10:00:01+00:00"},
                {"event": "enqueued", "role": "interactive", "request_id": "ui-1",
                 "backend_run_id": "run-1", "priority": 10, "at": "2027-01-02T10:00:03+00:00"},
                {"event": "admitted", "role": "interactive", "request_id": "ui-1",
                 "backend_run_id": "run-1", "at": "2027-01-02T10:00:04+00:00"},
                {"event": "completed", "role": "interactive", "request_id": "ui-1",
                 "backend_run_id": "run-1", "at": "2027-01-02T10:00:05+00:00"},
                {"event": "admitted", "role": "background", "request_id": "bg-1",
                 "backend_run_id": "run-1", "at": "2027-01-02T10:00:06+00:00"},
                {"event": "completed", "role": "background", "request_id": "bg-1",
                 "backend_run_id": "run-1", "at": "2027-01-02T10:00:09+00:00"},
                {"event": "scheduler_decision", "backend_run_id": "run-1",
                 "decision": "interactive admitted ahead of queued background"},
            ]
            journal.write_text("\n".join(json.dumps(e) for e in events))
            evidence, sha256 = RUN.load_scheduler_evidence(str(journal))
            self.assertEqual(len(sha256), 64)
            verified = RUN.verify_scheduler_priority_evidence(evidence)
            self.assertEqual((verified["status"], verified["pattern"]), ("PASS", "queue_jump"))
            conflict = events + [dict(events[0], at="2027-01-02T10:00:02+00:00")]
            with self.assertRaises(ValueError):
                RUN.derive_scheduler_evidence(conflict)
            with self.assertRaises(ValueError):
                RUN.derive_scheduler_evidence([{"event": "enqueued", "role": "background",
                                                "request_id": "bg-1", "at": "2027-01-02T10:00:01"}])
        stop = {"request_id": "req-1", "started_at": 1.0, "stopped_at": 2.0,
                "stop_reason": "client_disconnect", "tokens_generated_after_stop": 0,
                "completed_normally": False}
        self.assertEqual(RUN.verify_server_stop_evidence(stop, "req-1")["status"], "PASS")
        self.assertEqual(RUN.verify_server_stop_evidence(stop, "other")["status"], "FAIL")
        self.assertEqual(RUN.verify_server_stop_evidence(dict(stop, tokens_generated_after_stop=3), "req-1")["status"], "FAIL")
        self.assertEqual(RUN.verify_server_stop_evidence(dict(stop, completed_normally=True), "req-1")["status"], "FAIL")
        self.assertEqual(RUN.verify_server_stop_evidence(stop, None)["status"], "NOT RUN")
        self.assertEqual(RUN.verify_server_stop_evidence(None, "req-1")["status"], "NOT RUN")
        inconsistent = {"overall": {"success_rate": 1.0, "passed": 5, "total": 5},
                        "by_kind": {"classification": {"success_rate": 1.0, "passed": 1, "total": 5,
                                                       "failure_classes": {}}}}
        self.assertEqual(RUN.quality_gate(inconsistent)["status"], "FAIL")
        with self.assertRaises(ValueError):
            RUN.quality_gate(inconsistent, threshold=True)

    def test_cancellation_server_stop_local_fixture(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), CancelFixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/v1"
            cancel = RUN.cancel_probe(base, "fixture-model", "test-key", timeout=10)
            self.assertTrue(cancel["ok"])
            self.assertEqual(cancel["server_request_id"], "cancel-fixture-1")
            self.assertEqual(cancel["server_stop_status"], "NOT RUN")
            deadline = time.time() + 5
            while "stopped_at" not in CancelFixtureHandler.record and time.time() < deadline:
                time.sleep(0.02)
            self.assertIn("stopped_at", CancelFixtureHandler.record)
            verified = RUN.verify_server_stop_evidence(
                dict(CancelFixtureHandler.record), cancel["server_request_id"])
            self.assertEqual(verified["status"], "PASS")
            self.assertTrue(verified["server_stop_verified"])
        finally:
            server.shutdown(); server.server_close()

    def test_failure_classification(self):
        self.assertEqual(RUN.classify_failure({"kind": "classification"}),
                         "correctness")
        self.assertEqual(RUN.classify_failure(
            {"kind": "structured-extraction", "expect_json_keys": ["a"]}),
            "format")
        self.assertEqual(RUN.classify_failure({"kind": "formatting"}),
                         "format")
        self.assertEqual(RUN.classify_failure({"kind": "long-context"}),
                         "context")
        self.assertEqual(RUN.classify_failure(
            error=ValueError("context length exceeded")), "context")
        self.assertEqual(RUN.classify_failure(
            error=Exception("request cancelled by client")), "cancellation")
        self.assertEqual(RUN.classify_failure(error=TimeoutError("slow")),
                         "timeout")
        self.assertEqual(RUN.classify_failure(
            error=Exception("CUDA out of memory")), "resource")
        self.assertEqual(RUN.classify_failure(
            error=ConnectionError("refused")), "harness")
        for name in RUN.FAILURE_CLASSES:
            self.assertIn(name, ("correctness", "format", "context",
                                 "cancellation", "timeout", "resource",
                                 "harness"))
        rows = [
            {"case": "a", "kind": "classification", "phase": "warm",
             "repeat": 0, "ok": False, "failure_class": "correctness",
             "seconds": 1.0, "error": "wrong label"},
            {"case": "b", "kind": "structured-extraction", "phase": "warm",
             "repeat": 0, "ok": False, "failure_class": "format",
             "seconds": 1.0, "error": "bad json"},
            {"case": "c", "kind": "classification", "phase": "warm",
             "repeat": 0, "ok": True, "failure_class": None,
             "seconds": 1.0, "usage": {}, "output_chars": 3},
        ]
        summary = RUN.summarize(rows)
        self.assertEqual(summary["overall"]["failure_classes"],
                         {"correctness": 1, "format": 1})
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "rows.csv"
            RUN.write_csv(path, rows)
            with path.open(newline="") as handle:
                parsed = list(csv.DictReader(handle))
            self.assertEqual([r["failure_class"] for r in parsed],
                             ["correctness", "format", ""])

if __name__ == "__main__":
    unittest.main()
