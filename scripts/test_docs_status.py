import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"


def read(name):
    return " ".join((DOCS / name).read_text().split())


class DocsStatusTest(unittest.TestCase):
    def test_no_stale_eviction_current_claims(self):
        stale = [
            "eviction remains NOT RUN",
            "eviction remains unproven",
            "issue 3 open",
            "issue #3 stays open",
            "merge stays held",
            "pressure eviction NOT RUN,",
            "Resource-pressure eviction | NOT RUN,",
        ]
        for path in sorted(DOCS.glob("*.md")):
            text = " ".join(path.read_text().split())
            for phrase in stale:
                self.assertNotIn(phrase, text, f"{phrase!r} in {path.name}")

    def test_eviction_reconciled_facts_present(self):
        for name in ("benchmark-report.md", "operations.md"):
            text = read(name)
            for phrase in (
                "genuine upstream",
                "PR #13 merged",
                "issue #3 closed",
                "UNLOADED alone does not prove eviction",
                "STOPPED and",
                "IDLE do not prove eviction",
                "akho_pressure_orchestration",
                "not upstream eviction",
                "no EVICTED runtime state",
            ):
                self.assertIn(phrase, text, f"{phrase!r} missing in {name}")

    def test_quality_criteria_and_classification(self):
        baseline = read("benchmark-baseline.md")
        for phrase in (
            "Model quality acceptance criteria",
            "per-kind",
            "80 percent",
            "zero per-kind",
            "Structured output",
            "Exact instruction adherence",
            "Repeatability",
            "Context probe",
            "Cancellation",
            "Error probes",
            "predeclared budget",
            "varied-content needle",
            "--warm-p95-latency-budget-seconds",
            "--scheduler-priority-evidence",
            "Failure classification",
            "failure_class",
            "--mode exploratory",
            "qualification_evidence false",
            "not be presented as a pure runtime",
            "unattended bounded delegation",
            "gates.evidence_matrix",
            "accepted_for_unattended_delegation",
            "queue jump",
            "preemption",
            "85 to 115 percent",
            "--context-seed",
            "--latency-budget-config",
            "declared_for",
            "--cancellation-evidence",
            "tokens_generated_after_stop",
            "JSONL journal events",
            "internally consistent",
        ):
            self.assertIn(phrase, baseline)
        report = read("benchmark-report.md")
        for phrase in (
            "Quality gate classification",
            "12/24",
            "18/24",
            "neither artifact is accepted for unattended",
            "classification 0/6 FAIL",
            "text transformation 0/3 FAIL",
        ):
            self.assertIn(phrase, report)

    def test_hardware_matrix_honest_not_run(self):
        deployment = read("deployment.md")
        for phrase in (
            "Hardware qualification matrix",
            "Jetson Thor",
            "Live multi-GPU host",
            "mock per-device scheduling tests are not live proof",
            "unified memory recorded as",
            "at least two GPUs discovered",
            "PASS, single-GPU only",
            "scripts/hardware_matrix.py",
            "fails closed on unknown identity",
            "multi-GPU NOT RUN, Jetson NOT RUN",
            "caller-supplied multi-GPU file is not live multi-GPU proof",
            "reason_code",
            "insufficient_live_devices",
            "live_jetson_evidence_absent",
            "qualification_status",
            "--require",
            "no retry loop",
        ):
            self.assertIn(phrase, deployment)

    def test_instance_identity_contract(self):
        contract = read("integration-contract.md")
        operations = read("operations.md")
        for phrase in (
            "Placeholder aliases are not model identity",
            "architecture and parameter size",
            "quantization, configured context, parallel slots",
            "Duplicate Instances of one model",
            "never renumbered",
            "endpoint plus the LlamaRack Instance UUID",
            "slug is the exact public model ID",
            "scripts/model_identity.py plan",
        ):
            self.assertIn(phrase, contract, phrase)
        for phrase in (
            "Instance identity migration",
            "only while every Instance to rename is UNLOADED",
            "inference API keys are preserved",
            "Any failure, including an .env update failure, rolls",
            "exactly UNLOADED",
            "persisted atomically before any Instance is renamed",
            "status rollback_failed",
            "inference API key is required before",
            "does not load a model",
            "Do not hand-edit the manager database",
        ):
            self.assertIn(phrase, operations, phrase)
        for path in sorted(DOCS.glob("*.md")):
            text = path.read_text()
            self.assertNotIn("fleet-a", text, path.name)
            self.assertNotIn("fleet-b", text, path.name)

    def test_no_em_dash_in_docs(self):
        for path in sorted(DOCS.glob("*.md")):
            self.assertNotIn("\u2014", path.read_text(), path.name)


if __name__ == "__main__":
    unittest.main()
