import pathlib
import subprocess
from unittest import mock
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import hardware_matrix as hm

ONE = "0, GPU-aaa, Example GPU, 550.1, 8.9, 78, 20475\n"
TWO = ONE + "1, GPU-bbb, Example GPU, 550.1, 8.9, 90, 20475\n"


def row(matrix, gate):
    return next(r for r in matrix["rows"] if r["gate"] == gate)


class HardwareMatrixTest(unittest.TestCase):
    def test_single_gpu_live_shape_and_not_run_gates(self):
        devices = hm.parse_nvidia_smi(ONE)
        matrix = hm.build_matrix(devices, host_label="host-a", arch="x86_64",
                                 container_devices=devices,
                                 container_source="live-container-nvidia-smi")
        self.assertEqual(matrix["gpu_count"], 1)
        self.assertEqual(row(matrix, "gpu_discovery")["status"], "PASS")
        self.assertEqual(row(matrix, "container_gpu_access")["status"], "PASS")
        self.assertEqual(row(matrix, "single_gpu_discovery")["status"], "PASS")
        self.assertEqual(row(matrix, "multi_gpu_discovery")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "jetson_qualification")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "spanning_placement")["status"], "NOT RUN")

    def test_multi_gpu_discovery_is_not_placement_proof(self):
        matrix = hm.build_matrix(hm.parse_nvidia_smi(TWO), arch="x86_64")
        self.assertEqual(row(matrix, "multi_gpu_discovery")["status"], "PASS")
        self.assertEqual(row(matrix, "concurrent_agents")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "spanning_placement")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "container_gpu_access")["status"], "NOT RUN")

    def test_unknown_identity_fails_closed(self):
        devices = hm.parse_nvidia_smi("0, [N/A], unknown, [N/A], 8.9, 0, 8192\n")
        matrix = hm.build_matrix(devices, arch="aarch64")
        self.assertEqual(row(matrix, "gpu_discovery")["status"], "FAIL")
        self.assertEqual(row(matrix, "single_gpu_discovery")["status"], "FAIL")
        self.assertEqual(row(matrix, "jetson_qualification")["status"], "NOT RUN")

    def test_container_uuid_mismatch_fails(self):
        host = hm.parse_nvidia_smi(ONE)
        container = hm.parse_nvidia_smi(ONE.replace("GPU-aaa", "GPU-zzz"))
        matrix = hm.build_matrix(host, container_devices=container)
        self.assertEqual(row(matrix, "container_gpu_access")["status"], "FAIL")

    def test_caller_supplied_discovery_is_not_live_proof(self):
        devices = hm.parse_nvidia_smi(TWO)
        matrix = hm.build_matrix(devices, arch="x86_64", container_devices=devices,
                                 discovery_source="caller-supplied-file",
                                 container_source="caller-supplied-file")
        self.assertEqual(row(matrix, "gpu_discovery")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "container_gpu_access")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "single_gpu_discovery")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "multi_gpu_discovery")["status"], "NOT RUN")
        self.assertEqual(row(matrix, "jetson_qualification")["status"], "NOT RUN")

    def test_container_check_overrides_entrypoint_and_cleans_timeout(self):
        calls = []
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["docker", "rm", "-f"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise subprocess.TimeoutExpired(cmd, 60)
        with mock.patch.object(hm.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(hm.subprocess, "run", side_effect=fake_run):
            devices, status, reason = hm.discover_container("example-image")
        self.assertIsNone(devices)
        self.assertEqual(status, "FAIL")
        self.assertIn("timed out", reason)
        run_cmd = next(cmd for cmd in calls if cmd[:2] == ["docker", "run"])
        self.assertIn("--entrypoint", run_cmd)
        self.assertEqual(run_cmd[run_cmd.index("--entrypoint") + 1], "nvidia-smi")
        self.assertTrue(any(cmd[:3] == ["docker", "rm", "-f"] for cmd in calls))


    def test_blockers_reason_codes_and_require_gate(self):
        matrix = hm.build_matrix(hm.parse_nvidia_smi(ONE), arch="aarch64")
        self.assertEqual(matrix["qualification_status"], "NOT RUN")
        self.assertIn("jetson_qualification", matrix["blockers"])
        self.assertIn("multi_gpu_discovery", matrix["blockers"])
        self.assertEqual(row(matrix, "jetson_qualification")["reason_code"],
                         "live_jetson_evidence_absent")
        self.assertTrue(row(matrix, "jetson_qualification")["required_evidence"])
        self.assertEqual(row(matrix, "multi_gpu_discovery")["reason_code"],
                         "insufficient_live_devices")
        self.assertIn("Qualification status: NOT RUN", hm.render_markdown(matrix))
        supplied = hm.build_matrix(hm.parse_nvidia_smi(TWO), arch="x86_64",
                                   discovery_source="caller-supplied-file")
        self.assertEqual(row(supplied, "multi_gpu_discovery")["reason_code"],
                         "caller_supplied_not_live_proof")
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "smi.csv"; path.write_text(ONE)
            self.assertEqual(hm.main(["--nvidia-smi-file", str(path),
                                      "--require", "jetson_qualification"]), 1)
            self.assertEqual(hm.main(["--nvidia-smi-file", str(path),
                                      "--require", "no_such_gate"]), 2)

    def test_invalid_discovery_rejected(self):
        for text in ("", "0, GPU-a, Name\n", ONE + ONE,
                     "0, GPU-a, Name, 1, 8.9, 999, 10\n"):
            with self.assertRaises(ValueError):
                hm.parse_nvidia_smi(text)
        matrix = hm.build_matrix(None, discovery_error="nvidia-smi failed")
        self.assertEqual(row(matrix, "gpu_discovery")["status"], "FAIL")
        self.assertIn("NOT RUN", hm.render_markdown(matrix))


if __name__ == "__main__":
    unittest.main()
