#!/usr/bin/env python3
# Generic hardware qualification matrix discovery. Discovery alone never
# proves inference, Jetson, spanning placement, or concurrent-agent gates.
import argparse
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys

QUERY = "index,uuid,name,driver_version,compute_cap,memory.used,memory.total"
UNKNOWN = {"", "unknown", "[n/a]", "n/a", "none", "null"}


def _known(value):
    return isinstance(value, str) and value.strip().lower() not in UNKNOWN


def parse_nvidia_smi(text):
    devices = []
    for line in (text or "").strip().splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 7:
            raise ValueError("nvidia-smi row must have index, uuid, name, driver, compute capability, used and total")
        index, uuid = parts[0], parts[1]
        name = ", ".join(parts[2:-4])
        driver, compute_cap, used, total = parts[-4:]
        try:
            device = {"index": int(index), "uuid": uuid, "name": name,
                      "driver_version": driver, "compute_capability": float(compute_cap),
                      "used_mib": int(used), "total_mib": int(total)}
        except ValueError as error:
            raise ValueError(f"invalid nvidia-smi numeric field in row: {line}") from error
        if device["index"] < 0 or device["compute_capability"] <= 0:
            raise ValueError("GPU index and compute capability must be positive")
        if device["used_mib"] < 0 or device["total_mib"] <= 0 or device["used_mib"] > device["total_mib"]:
            raise ValueError("GPU memory fields are inconsistent")
        devices.append(device)
    if not devices:
        raise ValueError("nvidia-smi discovered no GPU devices")
    if len({d["index"] for d in devices}) != len(devices):
        raise ValueError("duplicate GPU index in discovery")
    uuids = [d["uuid"] for d in devices if _known(d["uuid"])]
    if len(set(uuids)) != len(uuids):
        raise ValueError("duplicate GPU uuid in discovery")
    return sorted(devices, key=lambda d: d["index"])


def identity_status(devices):
    bad = []
    for device in devices:
        missing = [field for field in ("uuid", "name", "driver_version")
                   if not _known(device.get(field))]
        if missing:
            bad.append({"index": device.get("index"), "missing": missing})
    return bad


def discover_live():
    if not shutil.which("nvidia-smi"):
        return None, "nvidia-smi is not available on this host"
    out = subprocess.run(["nvidia-smi", f"--query-gpu={QUERY}",
                          "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        return None, (out.stderr or out.stdout).strip()[:300] or "nvidia-smi failed"
    return parse_nvidia_smi(out.stdout), None


def discover_container(image):
    if not image:
        return None, "NOT RUN", "no container image was declared for container GPU access"
    if not shutil.which("docker"):
        return None, "NOT RUN", "docker is not available on this host"
    inspect = subprocess.run(["docker", "image", "inspect", image],
                             capture_output=True, text=True, timeout=15)
    if inspect.returncode != 0:
        return None, "NOT RUN", "declared container image is not present locally; this tool never pulls"
    name = f"akho-hw-matrix-{os.getpid()}"
    try:
        out = subprocess.run(["docker", "run", "--rm", "--name", name, "--gpus", "all",
                              "--entrypoint", "nvidia-smi", image,
                              f"--query-gpu={QUERY}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=15)
        return None, "FAIL", "container nvidia-smi timed out; check container removed"
    if out.returncode != 0:
        return None, "FAIL", (out.stderr or out.stdout).strip()[:300] or "container nvidia-smi failed"
    return parse_nvidia_smi(out.stdout), "PASS", "container nvidia-smi completed"


def build_matrix(devices, host_label=None, arch=None, container_devices=None,
                 container_status="NOT RUN", container_reason="container check not run",
                 discovery_error=None, discovery_source="live-nvidia-smi",
                 container_source=None):
    live_discovery = discovery_source == "live-nvidia-smi"
    live_container = container_source == "live-container-nvidia-smi"
    arch = arch or platform.machine() or "unknown"
    host = host_label or platform.node() or "unknown"
    rows = []
    if discovery_error or not devices:
        rows.append({"gate": "gpu_discovery", "status": "FAIL",
                     "evidence": discovery_error or "no GPU devices discovered"})
        devices = []
    else:
        bad = identity_status(devices)
        rows.append({"gate": "gpu_discovery",
                     "status": "FAIL" if bad else "PASS" if live_discovery else "NOT RUN",
                     "evidence": {"gpu_count": len(devices), "devices": devices,
                                  "source": discovery_source,
                                  "unknown_identity": bad,
                                  "note": "live discovery" if live_discovery else
                                          "caller-supplied discovery is parsed evidence only, not live proof"}})
    container_ok = False
    if container_devices is not None and devices:
        host_uuids = sorted(d["uuid"] for d in devices)
        container_uuids = sorted(d["uuid"] for d in container_devices)
        container_ok = host_uuids == container_uuids and not identity_status(container_devices)
        rows.append({"gate": "container_gpu_access",
                     "status": "FAIL" if not container_ok else
                               "PASS" if live_container and live_discovery else "NOT RUN",
                     "evidence": {"gpu_count": len(container_devices),
                                  "uuid_match": host_uuids == container_uuids,
                                  "source": container_source,
                                  "reason": container_reason if live_container else
                                            "caller-supplied container discovery is not live proof"}})
    else:
        rows.append({"gate": "container_gpu_access",
                     "status": container_status if container_status in ("FAIL", "NOT RUN") else "NOT RUN",
                     "evidence": container_reason})
    count = len(devices)
    rows.append({"gate": "single_gpu_discovery",
                 "status": "FAIL" if count < 1 or identity_status(devices) else
                           "PASS" if live_discovery else "NOT RUN",
                 "evidence": f"{count} GPU device(s) discovered live on this host" if live_discovery
                             else f"{count} GPU device(s) in caller-supplied discovery, not live proof"})
    rows.append({"gate": "multi_gpu_discovery",
                 "status": "PASS" if count >= 2 and not identity_status(devices) and live_discovery else "NOT RUN",
                 "evidence": f"{count} GPU device(s) discovered; at least two on one host are required"
                             if count < 2 else "discovery only, placement and spanning remain separate gates"
                             if live_discovery else "caller-supplied multi-GPU discovery is not live proof"})
    for gate, reason in (
            ("llamarack_device_listing", "requires live LlamaRack hardware API evidence from the deployment"),
            ("inference_streaming_cancellation", "requires a real inference workload on this host"),
            ("unload_reload_cleanup", "requires live unload, reload and exact cleanup evidence"),
            ("concurrent_agents", "requires live concurrent-agent evidence on discovered devices"),
            ("spanning_placement", "requires live placement and capacity evidence on every target device"),
            ("jetson_qualification", "requires live discovery and inference on the Jetson itself; discovery elsewhere is not proof")):
        rows.append({"gate": gate, "status": "NOT RUN", "evidence": reason})
    required_evidence = {
        "gpu_discovery": ["live nvidia-smi discovery with known uuid, name and driver per device"],
        "container_gpu_access": ["live container nvidia-smi with device uuids matching the host"],
        "single_gpu_discovery": ["at least one live discovered GPU with known identity"],
        "multi_gpu_discovery": ["at least two GPUs discovered live on one host"],
        "llamarack_device_listing": ["live LlamaRack hardware API device listing matching discovered uuids"],
        "inference_streaming_cancellation": ["real inference, streaming and cancellation on this host"],
        "unload_reload_cleanup": ["live unload, reload and cleanup restoring exact initial states"],
        "concurrent_agents": ["live concurrent agents on discovered devices with per-device evidence"],
        "spanning_placement": ["live placement with capacity evidence on every target device and queue isolation"],
        "jetson_qualification": ["live discovery on the Jetson itself: architecture, memory model, driver, container runtime, device listing and real inference"],
    }
    for row in rows:
        if row["status"] == "PASS":
            continue
        gate = row["gate"]
        if row["status"] == "FAIL":
            reason_code = "evidence_failed_or_identity_unknown"
        elif gate == "multi_gpu_discovery" and count < 2:
            reason_code = "insufficient_live_devices"
        elif gate == "jetson_qualification":
            reason_code = "live_jetson_evidence_absent"
        elif not live_discovery or (gate == "container_gpu_access" and not live_container):
            reason_code = "caller_supplied_not_live_proof"
        else:
            reason_code = "live_evidence_absent"
        row["reason_code"] = reason_code
        row["required_evidence"] = required_evidence.get(gate, ["live evidence for this gate"])
    blockers = [row["gate"] for row in rows if row["status"] != "PASS"]
    qualification_status = "PASS" if not blockers else "FAIL" if any(r["status"] == "FAIL" for r in rows) else "NOT RUN"
    return {"host": host, "arch": arch, "gpu_count": count,
            "discovery_source": discovery_source, "container_source": container_source,
            "devices": devices, "rows": rows,
            "qualification_status": qualification_status, "blockers": blockers,
            "note": "single-GPU discovery, a mock, or a fixture is not Jetson or multi-GPU proof"}


def render_markdown(matrix):
    lines = [f"# Hardware qualification matrix: {matrix['host']}",
             "",
             f"Arch: {matrix['arch']}. GPUs discovered: {matrix['gpu_count']}.",
             f"Qualification status: {matrix.get('qualification_status', 'NOT RUN')}. "
             f"Blockers: {', '.join(matrix.get('blockers') or []) or 'none'}.",
             "",
             "| Gate | Status | Evidence |",
             "|---|---|---|"]
    for row in matrix["rows"]:
        evidence = row["evidence"]
        if not isinstance(evidence, str):
            evidence = json.dumps(evidence, sort_keys=True)
        lines.append(f"| {row['gate']} | {row['status']} | {evidence.replace('|', '/').replace(chr(10), ' ')} |")
    lines.extend(["", matrix["note"] + ".", ""])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--host-label")
    parser.add_argument("--nvidia-smi-file",
                        help="recorded nvidia-smi CSV input instead of live discovery; labeled caller supplied")
    parser.add_argument("--container-image",
                        help="locally present image for container GPU access; never pulled")
    parser.add_argument("--container-nvidia-smi-file",
                        help="recorded container nvidia-smi CSV input; labeled caller supplied")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--require", default="",
                        help="comma-separated gates that must PASS; exit nonzero while any is FAIL or NOT RUN")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    discovery_error = None
    try:
        if args.nvidia_smi_file:
            devices = parse_nvidia_smi(pathlib.Path(args.nvidia_smi_file).read_text())
        else:
            devices, discovery_error = discover_live()
    except (OSError, ValueError) as error:
        devices, discovery_error = None, str(error)
    container_devices, container_status, container_reason = None, "NOT RUN", "container check not run"
    container_source = None
    try:
        if args.container_nvidia_smi_file:
            container_devices = parse_nvidia_smi(
                pathlib.Path(args.container_nvidia_smi_file).read_text())
            container_status, container_reason = "NOT RUN", "caller supplied container discovery"
            container_source = "caller-supplied-file"
        elif args.container_image:
            container_devices, container_status, container_reason = discover_container(args.container_image)
            container_source = "live-container-nvidia-smi" if container_devices is not None else None
    except (OSError, ValueError) as error:
        container_status, container_reason = "FAIL", str(error)
    matrix = build_matrix(devices, host_label=args.host_label,
                          container_devices=container_devices,
                          container_status=container_status,
                          container_reason=container_reason,
                          discovery_error=discovery_error,
                          discovery_source="caller-supplied-file" if args.nvidia_smi_file else "live-nvidia-smi",
                          container_source=container_source)
    text = render_markdown(matrix) if args.format == "markdown" else json.dumps(matrix, indent=2) + "\n"
    if args.out:
        pathlib.Path(args.out).write_text(text)
    print(text, end="" if text.endswith("\n") else "\n")
    required = [gate.strip() for gate in args.require.split(",") if gate.strip()]
    known = {row["gate"] for row in matrix["rows"]}
    unknown = [gate for gate in required if gate not in known]
    if unknown:
        print(f"unknown required gate(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    unmet = [gate for gate in required
             if next(row for row in matrix["rows"] if row["gate"] == gate)["status"] != "PASS"]
    if unmet:
        print(f"required gate(s) not PASS: {', '.join(unmet)}", file=sys.stderr)
        return 1
    return 1 if any(row["status"] == "FAIL" for row in matrix["rows"]) else 0


if __name__ == "__main__":
    sys.exit(main())
