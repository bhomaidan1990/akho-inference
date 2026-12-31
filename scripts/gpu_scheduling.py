#!/usr/bin/env python3
"""Per-GPU scheduling and Akho pressure orchestration for LlamaRack.

A single endpoint (one machine) may expose many GPU devices. Every device
is discovered live and scheduled independently: identity, VRAM capacity,
queue, placement, affinity and unload decisions are per device, never
per machine and never hardcoded to a device name or count.

Many agents may run at once on one GPU, on the same shared Instance
(bounded by its parallel slots and context capacity) or on different
resident Instances (bounded by per-device VRAM). An Instance is only
unloaded when it is truly idle: zero active agents, lower priority than
the waiting request, evictable and not always-on.

This orchestration is deliberately distinct from upstream LlamaRack
resource-pressure eviction. An Akho-requested unload is recorded with
cause akho_pressure_orchestration and observed state UNLOADED. Upstream
eviction is only claimed for strict EVICTED state with a new pressure
cause, exactly as scripts/pressure_eviction.py requires. Nothing here
weakens that proof or closes the upstream eviction gate.
"""
import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import pressure_eviction as pe

AKHO_CAUSE = "akho_pressure_orchestration"
READY = pe.READY


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(name, value, minimum):
    if not _is_int(value) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class GpuDevice:
    endpoint_id: str
    device_id: str
    total_mib: int
    used_mib: int
    index: object = None
    name: object = None
    backend: object = None
    uuid: object = None
    free_mib: object = None
    source: str = "discovered"

    @property
    def key(self):
        return (self.endpoint_id, self.device_id)

    def validate(self):
        if not self.endpoint_id or not self.device_id:
            raise ValueError("GPU device needs endpoint_id and device_id")
        _require_int("total_mib", self.total_mib, 1)
        _require_int("used_mib", self.used_mib, 0)
        if self.used_mib > self.total_mib:
            raise ValueError("GPU used_mib exceeds total_mib")
        if self.free_mib is not None:
            _require_int("free_mib", self.free_mib, 0)
            if self.free_mib > self.total_mib - self.used_mib:
                raise ValueError("GPU free_mib exceeds total minus used")
        if self.index is not None:
            _require_int("index", self.index, 0)
        return self

    @property
    def physical_free_mib(self):
        free = self.total_mib - self.used_mib
        if self.free_mib is not None:
            free = min(free, self.free_mib)
        return free

    def as_dict(self):
        return {
            "endpoint_id": self.endpoint_id, "device_id": self.device_id,
            "index": self.index, "name": self.name, "backend": self.backend,
            "uuid": self.uuid, "total_mib": self.total_mib,
            "used_mib": self.used_mib, "free_mib": self.physical_free_mib,
            "source": self.source,
        }


@dataclass
class ResidentInstance:
    slug: str
    endpoint_id: str
    device_ids: tuple
    vram_mib_by_device: dict
    priority: int
    state: str = "READY"
    active_agents: int = 0
    parallel_slots: int = 1
    context_capacity_tokens: int = 0
    context_used_tokens: int = 0
    always_on: bool = False
    evictable: bool = True
    idle_seconds: float = 0.0

    def validate(self, devices):
        if not self.slug or not self.endpoint_id:
            raise ValueError("resident needs slug and endpoint_id")
        if not self.device_ids or len(set(self.device_ids)) != len(self.device_ids):
            raise ValueError(f"resident {self.slug} needs unique device_ids")
        for device_id in self.device_ids:
            if (self.endpoint_id, device_id) not in devices:
                raise ValueError(f"resident {self.slug} on undiscovered device {device_id}")
            _require_int("vram_mib_by_device", self.vram_mib_by_device.get(device_id), 1)
        if set(self.vram_mib_by_device) != set(self.device_ids):
            raise ValueError(f"resident {self.slug} VRAM map must match device_ids")
        _require_int("priority", self.priority, -1000000)
        _require_int("active_agents", self.active_agents, 0)
        _require_int("parallel_slots", self.parallel_slots, 1)
        _require_int("context_capacity_tokens", self.context_capacity_tokens, 0)
        _require_int("context_used_tokens", self.context_used_tokens, 0)
        if self.context_capacity_tokens and self.context_used_tokens > self.context_capacity_tokens:
            raise ValueError(f"resident {self.slug} context used exceeds capacity")
        if self.active_agents > self.parallel_slots:
            raise ValueError(f"resident {self.slug} active agents exceed parallel slots")
        if not isinstance(self.always_on, bool) or not isinstance(self.evictable, bool):
            raise ValueError("always_on and evictable must be booleans")
        if not isinstance(self.state, str) or not self.state:
            raise ValueError("resident state must be a non-empty string")
        return self

    @property
    def truly_idle(self):
        return self.state in READY and self.active_agents == 0


@dataclass
class AdmissionRequest:
    request_id: str
    slug: str
    endpoint_id: str
    priority: int
    vram_mib: int = 0
    vram_mib_by_device: dict = field(default_factory=dict)
    context_tokens: int = 0
    preferred_device_ids: tuple = ()
    allowed_device_ids: tuple = ()
    strict_affinity: bool = False
    group: str = "default"
    seq: int = 0
    enqueued_at_seq: int = 0

    def validate(self):
        if not self.request_id or not self.slug or not self.endpoint_id:
            raise ValueError("request needs request_id, slug and endpoint_id")
        _require_int("priority", self.priority, -1000000)
        _require_int("context_tokens", self.context_tokens, 0)
        if self.vram_mib_by_device:
            for device_id, value in self.vram_mib_by_device.items():
                if not device_id:
                    raise ValueError("request VRAM device_id must be non-empty")
                _require_int("vram_mib_by_device", value, 1)
        else:
            _require_int("vram_mib", self.vram_mib, 1)
        return self


def parse_nvidia_smi(text, endpoint_id):
    devices = []
    for line in text.strip().splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 5:
            raise ValueError("nvidia-smi row must have index, uuid, name, used, total")
        index, uuid, name, used, total = parts[:5]
        devices.append(GpuDevice(
            endpoint_id=endpoint_id, device_id=f"nvidia:{index}",
            index=int(index), uuid=uuid or None, name=name or None,
            backend="cuda", used_mib=int(used), total_mib=int(total),
            source="nvidia-smi").validate())
    if not devices:
        raise ValueError("nvidia-smi discovered no GPU devices")
    if len({d.index for d in devices}) != len(devices):
        raise ValueError("duplicate GPU index in nvidia-smi discovery")
    return devices


def resource_snapshot_devices(endpoint_id="local"):
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,uuid,name,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if out.returncode != 0 or not out.stdout.strip():
            return []
        return parse_nvidia_smi(out.stdout, endpoint_id)
    except Exception:
        return []


def _mib_from(payload, mib_key, bytes_key):
    if _is_int(payload.get(mib_key)):
        return payload[mib_key]
    if _is_int(payload.get(bytes_key)):
        return payload[bytes_key] // (1024 * 1024)
    return None


def parse_hardware_payload(payload, endpoint_id):
    gpus = None
    if isinstance(payload, dict):
        for key in ("gpus", "devices", "gpu_devices"):
            if isinstance(payload.get(key), list):
                gpus = payload[key]
                break
        if gpus is None and isinstance(payload.get("hardware"), dict):
            return parse_hardware_payload(payload["hardware"], endpoint_id)
    elif isinstance(payload, list):
        gpus = payload
    if not gpus:
        raise ValueError("hardware payload contains no GPU devices")
    devices = []
    for item in gpus:
        if not isinstance(item, dict):
            raise ValueError("hardware GPU entry must be an object")
        device_id = item.get("id") or item.get("device_id") or item.get("deviceId")
        total = _mib_from(item, "total_mib", "total_bytes")
        used = _mib_from(item, "used_mib", "used_bytes")
        free = _mib_from(item, "free_mib", "free_bytes")
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("hardware GPU entry needs a device id")
        if total is None or used is None:
            raise ValueError("hardware GPU entry needs total and used VRAM")
        index = item.get("index")
        devices.append(GpuDevice(
            endpoint_id=endpoint_id, device_id=device_id,
            index=index if _is_int(index) else None,
            name=item.get("name"), backend=item.get("backend"),
            uuid=item.get("uuid"), total_mib=total, used_mib=used,
            free_mib=free, source="llamarack-hardware").validate())
    if len({d.device_id for d in devices}) != len(devices):
        raise ValueError("duplicate GPU device id in hardware discovery")
    return devices


def merge_discovery(nvidia_devices, hardware_devices):
    """Canonical identity is the LlamaRack device id used for placement.

    nvidia-smi identity (index, uuid) is attached by index. Any count or
    index mismatch fails closed: scheduling on a guessed device is unsafe.
    """
    if hardware_devices and nvidia_devices:
        if len(hardware_devices) != len(nvidia_devices):
            raise ValueError("GPU discovery count mismatch between hardware API and nvidia-smi")
        by_index = {d.index: d for d in nvidia_devices}
        merged = []
        for device in hardware_devices:
            match = by_index.get(device.index) if device.index is not None else None
            if match is None:
                if len(nvidia_devices) == 1 and len(hardware_devices) == 1:
                    match = nvidia_devices[0]
                else:
                    raise ValueError("GPU discovery index mismatch between hardware API and nvidia-smi")
            if abs(match.total_mib - device.total_mib) > 256:
                raise ValueError("GPU total VRAM mismatch between discovery sources")
            merged.append(GpuDevice(
                endpoint_id=device.endpoint_id, device_id=device.device_id,
                index=match.index, name=device.name or match.name,
                backend=device.backend or match.backend, uuid=match.uuid,
                total_mib=device.total_mib,
                used_mib=max(device.used_mib, match.used_mib),
                free_mib=(min(device.free_mib,
                              device.total_mib - max(device.used_mib, match.used_mib))
                          if device.free_mib is not None else None),
                source="llamarack-hardware+nvidia-smi").validate())
        return merged
    devices = hardware_devices or nvidia_devices
    if not devices:
        raise ValueError("no GPU devices discovered")
    return list(devices)


def classify_transition(observed_state, upstream_cause, requested_cause=None,
                        new_eviction_log=False):
    if observed_state == "EVICTED" and pe.cause_proves_pressure(upstream_cause):
        return "upstream_evicted"
    if observed_state == "UNLOADED" and new_eviction_log and pe.cause_proves_pressure(upstream_cause):
        return "upstream_evicted"
    if observed_state == "UNLOADED" and requested_cause == AKHO_CAUSE:
        return "akho_requested_unload"
    if observed_state == "UNLOADED":
        return "unloaded_other_cause"
    return "other_state"


class Scheduler:
    """Admission, per-device queues and unload planning for one fleet view.

    Devices and residents may span endpoints, but every capacity, queue
    and placement decision is keyed by (endpoint_id, device_id).
    """

    def __init__(self, devices, residents=(), reserve_mib=0,
                 budget_mib_by_device=None, default_budget_mib=None,
                 aging_step=1, fairness_penalty=1):
        self.devices = {}
        for device in devices:
            device.validate()
            if device.key in self.devices:
                raise ValueError(f"duplicate GPU device {device.key}")
            self.devices[device.key] = device
        if not self.devices:
            raise ValueError("scheduler needs at least one discovered GPU device")
        _require_int("reserve_mib", reserve_mib, 0)
        self.reserve_mib = reserve_mib
        self.budget_mib_by_device = dict(budget_mib_by_device or {})
        for key, value in self.budget_mib_by_device.items():
            _require_int("budget_mib", value, 1)
            if key not in self.devices:
                raise ValueError(f"budget for undiscovered device {key}")
            if value > self.devices[key].total_mib:
                raise ValueError("device budget exceeds discovered total VRAM")
        if default_budget_mib is not None:
            _require_int("default_budget_mib", default_budget_mib, 1)
        self.default_budget_mib = default_budget_mib
        self.residents = {}
        for resident in residents:
            resident.validate(self.devices)
            resident_key = (resident.endpoint_id, resident.slug)
            if resident_key in self.residents:
                raise ValueError(f"duplicate resident {resident_key}")
            self.residents[resident_key] = resident
        for key, device in self.devices.items():
            allocated = sum(r.vram_mib_by_device.get(device.device_id, 0)
                            for r in self.residents.values()
                            if r.endpoint_id == device.endpoint_id and r.state in READY)
            if allocated > device.total_mib:
                raise ValueError(f"resident VRAM exceeds total on {device.device_id}")
            if allocated > device.used_mib + 256:
                raise ValueError(f"resident VRAM exceeds discovered used VRAM on {device.device_id}")
        self.queues = {key: [] for key in self.devices}
        self.served_by_group = {}
        self.seq = 0
        self.aging_step = aging_step
        self.fairness_penalty = fairness_penalty
        self.leases = {}

    def capacity_mib(self, key):
        device = self.devices[key]
        capacity = device.total_mib - self.reserve_mib
        budget = self.budget_mib_by_device.get(key, self.default_budget_mib)
        if budget is not None:
            capacity = min(capacity, budget)
        if capacity <= 0:
            raise ValueError("effective GPU capacity must be positive")
        return capacity

    def free_mib(self, key):
        device = self.devices[key]
        return self.capacity_mib(key) - device.used_mib

    def accounting(self):
        rows = []
        for key in sorted(self.devices):
            device = self.devices[key]
            resident_rows = [r for r in self.residents.values()
                             if r.endpoint_id == device.endpoint_id
                             and device.device_id in r.device_ids and r.state in READY]
            residents = [r.slug for r in resident_rows]
            rows.append({
                "endpoint_id": device.endpoint_id, "device_id": device.device_id,
                "index": device.index, "name": device.name, "uuid": device.uuid,
                "total_mib": device.total_mib, "used_mib": device.used_mib,
                "physical_free_mib": device.physical_free_mib,
                "capacity_mib": self.capacity_mib(key),
                "effective_free_mib": self.free_mib(key),
                "residents": sorted(residents),
                "active_agents": sum(r.active_agents for r in resident_rows),
                "queued": [r.request_id for r in self.ordered_queue(key)],
            })
        return rows

    def ordered_queue(self, key):
        def score(request):
            waited = max(0, self.seq - request.enqueued_at_seq)
            effective = (request.priority * 100
                         + waited * self.aging_step
                         - self.served_by_group.get(request.group, 0) * self.fairness_penalty)
            return (-effective, request.seq)
        return sorted(self.queues[key], key=score)

    def _candidate_keys(self, request):
        keys = [key for key in sorted(self.devices) if key[0] == request.endpoint_id]
        if request.allowed_device_ids:
            keys = [key for key in keys if key[1] in request.allowed_device_ids]
            if len(keys) != len(set(request.allowed_device_ids)):
                raise ValueError("request allows an undiscovered GPU device")
        if request.vram_mib_by_device:
            wanted = set(request.vram_mib_by_device)
            keys = [key for key in keys if key[1] in wanted]
            if {key[1] for key in keys} != wanted:
                raise ValueError("request VRAM map names an undiscovered GPU device")
            return keys
        if request.preferred_device_ids:
            preferred = [key for key in keys if key[1] in request.preferred_device_ids]
            if len(preferred) != len(set(request.preferred_device_ids)):
                raise ValueError("request prefers an undiscovered GPU device")
            if request.strict_affinity:
                return preferred
            rest = [key for key in keys if key not in preferred]
            return preferred + rest
        return keys

    def _unload_candidates(self, request, key):
        device_id = key[1]
        candidates = []
        for resident in self.residents.values():
            if resident.endpoint_id != request.endpoint_id:
                continue
            if device_id not in resident.device_ids:
                continue
            if resident.slug == request.slug:
                continue
            if not resident.truly_idle:
                continue
            if resident.always_on or not resident.evictable:
                continue
            if resident.priority >= request.priority:
                continue
            candidates.append(resident)
        candidates.sort(key=lambda r: (r.priority, -r.idle_seconds,
                                       -r.vram_mib_by_device[device_id], r.slug))
        return candidates

    def _resident_affinity_ok(self, request, resident):
        resident_devices = set(resident.device_ids)
        if request.allowed_device_ids and not resident_devices <= set(request.allowed_device_ids):
            return False
        if request.vram_mib_by_device and resident_devices != set(request.vram_mib_by_device):
            return False
        if request.strict_affinity and request.preferred_device_ids:
            return resident_devices == set(request.preferred_device_ids)
        return True

    def decide(self, request):
        request.validate()
        resident = self.residents.get((request.endpoint_id, request.slug))
        if resident is not None and resident.state in READY:
            if not self._resident_affinity_ok(request, resident):
                queue_device = ((request.preferred_device_ids or request.allowed_device_ids
                                 or tuple(request.vram_mib_by_device) or resident.device_ids)[0])
                if (request.endpoint_id, queue_device) not in self.devices:
                    raise ValueError("request affinity names an undiscovered GPU device")
                return self._queued(request, (request.endpoint_id, queue_device),
                                    "resident_device_affinity_mismatch")
            if resident.active_agents >= resident.parallel_slots:
                return self._queued(request, (resident.endpoint_id, resident.device_ids[0]),
                                    "shared_instance_slots_full")
            if request.context_tokens and resident.context_capacity_tokens:
                if resident.context_used_tokens + request.context_tokens > resident.context_capacity_tokens:
                    return self._queued(request, (resident.endpoint_id, resident.device_ids[0]),
                                        "shared_instance_context_full")
            return {
                "decision": "admit_shared", "request_id": request.request_id,
                "slug": request.slug, "endpoint_id": request.endpoint_id,
                "device_ids": list(resident.device_ids), "unload": [],
                "active_agents_before": resident.active_agents,
                "parallel_slots": resident.parallel_slots,
                "reason": "shared resident Instance has a free parallel slot",
            }
        keys = self._candidate_keys(request)
        if not keys:
            raise ValueError("no candidate GPU device for request")
        if request.vram_mib_by_device:
            return self._decide_multi_device(request, keys)
        options = []
        for position, key in enumerate(keys):
            free = self.free_mib(key)
            need = request.vram_mib
            if free >= need:
                options.append((0, position, free - need, key, []))
                continue
            victims = []
            freed = 0
            for candidate in self._unload_candidates(request, key):
                victims.append(candidate)
                freed += candidate.vram_mib_by_device[key[1]]
                if free + freed >= need:
                    break
            if free + freed >= need and victims:
                options.append((1, len(victims), position, key, victims))
        if options:
            options.sort(key=lambda item: item[:3])
            _, _, _, key, victims = options[0]
            return {
                "decision": "admit_after_unload" if victims else "admit",
                "request_id": request.request_id, "slug": request.slug,
                "endpoint_id": request.endpoint_id, "device_ids": [key[1]],
                "unload": [self._unload_item(v, key) for v in victims],
                "effective_free_mib_before": self.free_mib(key),
                "capacity_mib": self.capacity_mib(key),
                "requested_vram_mib": request.vram_mib,
                "reason": ("idle lower-priority unload frees the target device"
                           if victims else "target device has capacity"),
            }
        key = keys[0]
        blocked_active = any(
            r.endpoint_id == request.endpoint_id and key[1] in r.device_ids
            and r.state in READY and r.active_agents > 0 and r.priority < request.priority
            for r in self.residents.values())
        reason = "active_agents_protected" if blocked_active else "insufficient_capacity_no_eligible_victim"
        return self._queued(request, key, reason)

    def _decide_multi_device(self, request, keys):
        victims_by_key = {}
        for key in keys:
            free = self.free_mib(key)
            need = request.vram_mib_by_device[key[1]]
            if free >= need:
                continue
            freed = 0
            for candidate in self._unload_candidates(request, key):
                # A spanning victim frees its allocation on every device it
                # occupies, including devices considered after it was first
                # selected as a victim for another target device.
                victims_by_key[(candidate.endpoint_id, candidate.slug)] = candidate
                freed += candidate.vram_mib_by_device[key[1]]
                if free + freed >= need:
                    break
            if free + freed < need:
                return self._queued(request, keys[0],
                                    "insufficient_capacity_no_eligible_victim")
        victims = [victims_by_key[key] for key in sorted(victims_by_key)]
        return {
            "decision": "admit_after_unload" if victims else "admit",
            "request_id": request.request_id, "slug": request.slug,
            "endpoint_id": request.endpoint_id,
            "device_ids": [key[1] for key in keys],
            "unload": [self._unload_item(
                v, (v.endpoint_id, next(d for d in v.device_ids
                                        if d in request.vram_mib_by_device)))
                       for v in victims],
            "requested_vram_mib_by_device": dict(request.vram_mib_by_device),
            "reason": "all target devices have capacity after planned unloads" if victims
                      else "all target devices have capacity",
        }

    def _unload_item(self, resident, key):
        return {
            "slug": resident.slug, "endpoint_id": resident.endpoint_id,
            "device_ids": list(resident.device_ids),
            "target_device_id": key[1],
            "freed_mib_on_target": resident.vram_mib_by_device[key[1]],
            "freed_mib_by_device": dict(resident.vram_mib_by_device),
            "priority": resident.priority, "evictable": resident.evictable,
            "always_on": resident.always_on,
            "active_agents": resident.active_agents,
            "expected_state": "UNLOADED", "cause": AKHO_CAUSE,
            "actor": "akho_orchestrator",
            "upstream_eviction_claimed": False,
        }

    def _queued(self, request, key, reason):
        return {
            "decision": "queued", "request_id": request.request_id,
            "slug": request.slug, "endpoint_id": request.endpoint_id,
            "device_ids": [key[1]], "queue_device_id": key[1],
            "unload": [], "reason": reason,
        }

    def enqueue(self, request):
        if request.request_id in self.leases or any(
                queued.request_id == request.request_id
                for queue in self.queues.values() for queued in queue):
            raise ValueError(f"duplicate request {request.request_id}")
        self.seq += 1
        request.seq = self.seq
        request.enqueued_at_seq = self.seq
        decision = self.decide(request)
        if decision["decision"] == "queued":
            key = (request.endpoint_id, decision["queue_device_id"])
            self.queues[key].append(request)
            ordered = self.ordered_queue(key)
            decision["queue_position"] = [r.request_id for r in ordered].index(request.request_id) + 1
            decision["queue_order"] = [r.request_id for r in ordered]
        return decision

    def admit(self, request, decision, parallel_slots=1, context_capacity_tokens=0):
        if request.request_id in self.leases:
            raise ValueError(f"duplicate lease {request.request_id}")
        if decision["decision"] == "queued":
            raise ValueError("queued request cannot be admitted")
        if decision["unload"]:
            raise ValueError("unload plan must be executed and re-decided before admission")
        resident = self.residents.get((request.endpoint_id, request.slug))
        if resident is None or resident.state not in READY:
            device_ids = tuple(decision["device_ids"])
            if request.vram_mib_by_device:
                allocation = dict(request.vram_mib_by_device)
            else:
                allocation = {device_ids[0]: request.vram_mib}
            resident = ResidentInstance(
                slug=request.slug, endpoint_id=request.endpoint_id,
                device_ids=device_ids, vram_mib_by_device=allocation,
                priority=request.priority, state="READY", active_agents=0,
                parallel_slots=parallel_slots,
                context_capacity_tokens=context_capacity_tokens)
            resident.validate(self.devices)
            self.residents[(request.endpoint_id, request.slug)] = resident
            for device_id, mib in allocation.items():
                device = self.devices[(request.endpoint_id, device_id)]
                self.devices[device.key] = GpuDevice(
                    endpoint_id=device.endpoint_id, device_id=device.device_id,
                    index=device.index, name=device.name, backend=device.backend,
                    uuid=device.uuid, total_mib=device.total_mib,
                    used_mib=device.used_mib + mib, free_mib=None,
                    source=device.source).validate()
        resident.active_agents += 1
        resident.context_used_tokens += request.context_tokens
        resident.idle_seconds = 0.0
        self.leases[request.request_id] = request
        return decision

    def release(self, request_id):
        request = self.leases.pop(request_id, None)
        if request is None:
            raise ValueError(f"unknown lease {request_id}")
        resident = self.residents[(request.endpoint_id, request.slug)]
        resident.active_agents -= 1
        resident.context_used_tokens -= request.context_tokens
        if resident.active_agents < 0 or resident.context_used_tokens < 0:
            raise ValueError("lease accounting went negative")
        self.served_by_group[request.group] = self.served_by_group.get(request.group, 0) + 1
        return {"released": request_id, "slug": request.slug,
                "active_agents": resident.active_agents}

    def apply_unload(self, endpoint_id, slug, request_priority=None, expected_priority=None,
                     expected_evictable=None, expected_always_on=None):
        resident = self.residents.get((endpoint_id, slug))
        if resident is None:
            raise ValueError(f"unknown resident {(endpoint_id, slug)}")
        if not resident.truly_idle:
            raise ValueError(f"refusing to unload {slug}: not truly idle")
        if resident.always_on or not resident.evictable:
            raise ValueError(f"refusing to unload {slug}: eligibility changed")
        if request_priority is not None and resident.priority >= request_priority:
            raise ValueError(f"refusing to unload {slug}: priority eligibility changed")
        if expected_priority is not None and resident.priority != expected_priority:
            raise ValueError(f"refusing to unload {slug}: priority changed since planning")
        if expected_evictable is not None and resident.evictable != expected_evictable:
            raise ValueError(f"refusing to unload {slug}: evictable changed since planning")
        if expected_always_on is not None and resident.always_on != expected_always_on:
            raise ValueError(f"refusing to unload {slug}: always_on changed since planning")
        for device_id, mib in resident.vram_mib_by_device.items():
            device = self.devices[(resident.endpoint_id, device_id)]
            self.devices[device.key] = GpuDevice(
                endpoint_id=device.endpoint_id, device_id=device.device_id,
                index=device.index, name=device.name, backend=device.backend,
                uuid=device.uuid, total_mib=device.total_mib,
                used_mib=max(0, device.used_mib - mib), free_mib=None,
                source=device.source).validate()
        resident.state = "UNLOADED"
        resident.context_used_tokens = 0
        return {"endpoint_id": endpoint_id, "slug": slug,
                "state": "UNLOADED", "cause": AKHO_CAUSE}

    def process_queues(self):
        """Admit queued heads per device. A blocked device never blocks others."""
        admitted = []
        for key in sorted(self.queues):
            while self.queues[key]:
                ordered = self.ordered_queue(key)
                request = ordered[0]
                decision = self.decide(request)
                if decision["decision"] == "queued":
                    break
                if decision["unload"]:
                    admitted.append({"request_id": request.request_id,
                                     "decision": decision["decision"],
                                     "unload": decision["unload"]})
                    self.queues[key].remove(request)
                    break
                self.queues[key].remove(request)
                self.admit(request, decision)
                admitted.append({"request_id": request.request_id,
                                 "decision": decision["decision"],
                                 "device_ids": decision["device_ids"]})
        return admitted


def benchmark_concurrency(devices, residents, requests, **scheduler_kwargs):
    """Decision benchmark proving concurrent admission above one agent."""
    scheduler = Scheduler(devices, residents, **scheduler_kwargs)
    started = time.monotonic()
    decisions = []
    for request in requests:
        decision = scheduler.enqueue(request)
        if decision["decision"] != "queued" and not decision["unload"]:
            scheduler.admit(request, decision)
        decisions.append(decision)
    active = sum(r.active_agents for r in scheduler.residents.values())
    return {
        "requests": len(requests),
        "admitted_concurrent_agents": active,
        "queued": sum(1 for d in decisions if d["decision"] == "queued"),
        "decisions": decisions,
        "accounting": scheduler.accounting(),
        "seconds": time.monotonic() - started,
    }


def http_status(url):
    request = urllib.request.Request(url, method="GET")
    try:
        with pe.OPENER.open(request, timeout=10) as response:
            response.read(1024)
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except Exception:
        return None

class OrchestrationClient(pe.Client):
    def get_json(self, url, key=None):
        return self.request("GET", url, key)

    def instance_detail(self, slug):
        url = self.status_template.format(slug=urllib.parse.quote(slug, safe=""))
        result = self.request("GET", url, self.management_key)
        body = result.get("body") if result["ok"] else None
        detail = {k: v for k, v in result.items() if k != "body"}
        if not isinstance(body, dict):
            return None, detail
        merged = dict(body)
        runtime_url = url.rstrip("/") + "/runtime"
        runtime = self.request("GET", runtime_url, self.management_key)
        runtime_body = runtime.get("body") if runtime["ok"] else None
        if not isinstance(runtime_body, dict):
            return None, detail
        merged["runtime"] = runtime_body
        if pe.validate_instance_identity(merged, slug) is None:
            return None, detail
        for key in ("state", "gpu_devices", "gpus", "vram_used_bytes"):
            if key in runtime_body:
                merged[key] = runtime_body[key]
        return merged, detail


def _placement(detail):
    runtime = detail.get("runtime") if isinstance(detail.get("runtime"), dict) else {}
    for source in (runtime, detail):
        devices = source.get("gpu_devices")
        if isinstance(devices, list) and devices and all(isinstance(d, str) and d for d in devices):
            return list(devices)
        gpus = source.get("gpus")
        if isinstance(gpus, list) and gpus:
            ids = [g.get("device_id") or g.get("id") for g in gpus if isinstance(g, dict)]
            if ids and all(isinstance(d, str) and d for d in ids):
                return ids
    return []


def _config_flag(detail, key):
    value = detail.get(key)
    return value if isinstance(value, bool) else None


def _allocation(detail, placement, scalar_mib):
    if len(placement) == 1:
        return {placement[0]: scalar_mib}
    runtime = detail.get("runtime") if isinstance(detail.get("runtime"), dict) else {}
    allocation = {}
    for source in (runtime, detail):
        gpus = source.get("gpus")
        if not isinstance(gpus, list):
            continue
        for item in gpus:
            if not isinstance(item, dict):
                continue
            device_id = item.get("device_id") or item.get("id")
            mib = _mib_from(item, "vram_used_mib", "vram_used_bytes")
            if device_id in placement and _is_int(mib) and mib > 0:
                allocation[device_id] = mib
        if set(allocation) == set(placement):
            return allocation
    raise ValueError("spanning Instance needs live per-device VRAM accounting")


PRIORITY_RANKS = {"low": 1, "normal": 10, "high": 20}


def _priority(detail):
    if not isinstance(detail, dict):
        return None
    runtime = detail.get("runtime") if isinstance(detail.get("runtime"), dict) else {}
    values = []
    for source in (detail, runtime):
        for key in ("priority", "instance_priority"):
            if key not in source:
                continue
            value = source[key]
            if _is_int(value):
                values.append(value)
            elif isinstance(value, str) and value.strip().lower() in PRIORITY_RANKS:
                values.append(PRIORITY_RANKS[value.strip().lower()])
            else:
                return None
    if not values or len(set(values)) != 1:
        return None
    return values[0]


def _priority_matches(detail, expected):
    live = _priority(detail)
    return live is not None and _is_int(expected) and live == expected


def validate_live_config(args):
    pe.validate_private_url(args.base_url, "base URL")
    for label, template in (("status URL template", args.status_url_template),
                            ("stop URL template", args.stop_url_template)):
        if template:
            pe.validate_private_url(template, label, require_slug=True)
    if getattr(args, "hardware_url", ""):
        pe.validate_private_url(args.hardware_url, "hardware URL")
    if getattr(args, "gateway_url", ""):
        pe.validate_private_url(args.gateway_url, "gateway URL")
    slugs = [args.filler, args.victim, args.pressure]
    if len(set(slugs)) != 3 or not all(slugs):
        raise ValueError("filler, victim and pressure slugs must be distinct")
    if not args.pressure_priority > args.victim_priority:
        raise ValueError("pressure priority must exceed victim priority")
    if args.filler_priority < args.pressure_priority:
        raise ValueError("protected filler priority must be at least pressure priority")
    for name in ("filler_vram_mib", "victim_vram_mib", "pressure_vram_mib",
                 "budget_mib", "parallel_slots", "context_tokens"):
        _require_int(name, getattr(args, name), 1)
    _require_int("reserve_mib", args.reserve_mib, 0)
    if args.parallel_slots < 2:
        raise ValueError("parallel_slots must be at least 2 for concurrent-agent proof")
    if args.budget_mib < args.filler_vram_mib + args.victim_vram_mib:
        raise ValueError("budget must hold protected filler plus victim")
    if args.budget_mib >= args.filler_vram_mib + args.victim_vram_mib + args.pressure_vram_mib:
        raise ValueError("budget must create pressure: filler plus victim plus pressure must exceed it")
    if args.budget_mib < args.filler_vram_mib + args.pressure_vram_mib:
        raise ValueError("budget must hold filler plus pressure after victim unload")
    for name, value, low, high in (("timeout", args.timeout, 0.001, 3600),
                                   ("poll_interval", args.poll_interval, 0.001, 60)):
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} out of range")


def run_live(args):
    evidence = {
        "started_at": pe.now(), "mode": "dry-run" if args.dry_run else "live",
        "endpoint_id": args.endpoint_id, "base_url": args.base_url,
        "instances": {"filler": args.filler, "victim": args.victim,
                      "pressure": args.pressure},
        "config": {
            "priorities": {"filler": args.filler_priority, "victim": args.victim_priority,
                           "pressure": args.pressure_priority},
            "vram_estimates_mib": {"filler": args.filler_vram_mib,
                                   "victim": args.victim_vram_mib,
                                   "pressure": args.pressure_vram_mib},
            "budget_mib_per_target_device": args.budget_mib,
            "reserve_mib": args.reserve_mib,
            "parallel_slots": args.parallel_slots,
            "context_tokens_per_agent": args.context_tokens,
            "akho_unload_cause": AKHO_CAUSE,
        },
        "checks": {}, "events": [], "resources": {}, "result": "NOT RUN",
        "upstream_eviction": {"proven": False,
                              "note": "Akho-requested UNLOADED is not upstream EVICTED"},
    }

    def event(name, detail):
        evidence["events"].append({"at": pe.now(), "name": name, "detail": detail})

    def check(name, passed):
        evidence["checks"][name] = "PASS" if passed else "FAIL"
        return passed

    try:
        validate_live_config(args)
    except ValueError as error:
        evidence["error"] = str(error)
        return evidence, 2
    if args.dry_run:
        evidence["checks"]["config"] = "PASS"
        evidence["checks"]["live_orchestration"] = "NOT RUN"
        return evidence, 0
    if not args.confirm_pressure:
        evidence["error"] = "live run requires --confirm-pressure"
        return evidence, 2
    inference_key = os.environ.get(args.inference_key_env, "")
    management_key = os.environ.get(args.management_key_env, "")
    if not inference_key or not management_key:
        evidence["error"] = "inference and management keys must be set in named environment variables"
        return evidence, 2
    base = args.base_url.rstrip("/")
    status_template = args.status_url_template or base + "/api/v1/instances/{slug}"
    stop_template = args.stop_url_template or base + "/api/v1/instances/{slug}/stop"
    hardware_url = args.hardware_url or base + "/api/v1/hardware"
    client = OrchestrationClient(base, inference_key, management_key,
                                 status_template, args.timeout, stop_template)
    slugs = {"filler": args.filler, "victim": args.victim, "pressure": args.pressure}
    initial_states = {}
    cleanup_done = False

    canonical_by_index = {}

    def snapshot_devices():
        devices = resource_snapshot_devices(args.endpoint_id)
        if not canonical_by_index:
            return devices
        return [GpuDevice(
            endpoint_id=d.endpoint_id,
            device_id=canonical_by_index.get(d.index, d.device_id),
            index=d.index, name=d.name, backend=d.backend, uuid=d.uuid,
            total_mib=d.total_mib, used_mib=d.used_mib, source=d.source).validate()
            for d in devices]

    def device_used_by_index(devices):
        return {d.index: d.used_mib for d in devices}

    def restore(slug, desired):
        state, detail = client.instance_state(slug)
        event("cleanup_state_before_restore", {"slug": slug, "state": state,
                                               "desired": desired, "request": detail})
        if desired in READY and state not in READY:
            event("cleanup_reload", {"slug": slug,
                                     "result": pe.public_result(client.chat(slug, "Reply with the single word: ready"))})
        elif desired not in READY and state != desired:
            event("cleanup_stop", {"slug": slug, "result": client.stop_instance(slug)})
        restored, detail = client.instance_state(slug)
        event("cleanup_state_after_restore", {"slug": slug, "state": restored,
                                              "desired": desired, "request": detail})
        return restored == desired

    def cleanup():
        nonlocal cleanup_done
        if cleanup_done or not initial_states:
            return True
        cleanup_done = True
        evidence["resources"]["cleanup_before"] = [d.as_dict() for d in snapshot_devices()]
        results = {slug: restore(slug, initial_states[slug])
                   for slug in (args.pressure, args.victim, args.filler)
                   if slug in initial_states}
        evidence["resources"]["cleanup_after"] = [d.as_dict() for d in snapshot_devices()]
        return check("cleanup_exact_initial_states", bool(results) and all(results.values()))

    def finish(code):
        if initial_states:
            cleanup()
        if args.gateway_url:
            status = http_status(args.gateway_url)
            event("gateway_after", {"status": status})
            check("gateway_untouched_200", status == 200)
        passed = code == 0 and all(v == "PASS" for v in evidence["checks"].values())
        evidence["result"] = "PASS" if passed else "FAIL"
        evidence["finished_at"] = pe.now()
        return evidence, 0 if passed else 1

    health = client.request("GET", base + "/health")
    event("health", pe.public_result(health))
    if not check("health", health["ok"]):
        return finish(1)
    if args.gateway_url:
        status = http_status(args.gateway_url)
        event("gateway_before", {"status": status})
        check("gateway_before_200", status == 200)
    models = client.request("GET", base + "/v1/models", inference_key)
    model_ids = pe.public_result(models).get("models", [])
    event("discovery_models", pe.public_result(models))
    if not check("all_instances_discovered", all(s in model_ids for s in slugs.values())):
        return finish(1)

    hardware = client.get_json(hardware_url, management_key)
    hardware_devices = []
    hardware_error = None
    if hardware["ok"]:
        try:
            hardware_devices = parse_hardware_payload(hardware.get("body"), args.endpoint_id)
        except ValueError as error:
            hardware_error = str(error)
    else:
        hardware_error = f"hardware status {hardware.get('status')}"
    nvidia_devices = snapshot_devices()
    event("gpu_discovery", {
        "hardware_status": hardware.get("status"), "hardware_error": hardware_error,
        "hardware_devices": [d.as_dict() for d in hardware_devices],
        "nvidia_devices": [d.as_dict() for d in nvidia_devices]})
    try:
        devices = merge_discovery(nvidia_devices, hardware_devices)
        discovery_ok = bool(devices) and hardware_error is None and bool(nvidia_devices)
    except ValueError as error:
        event("gpu_discovery_mismatch", {"error": str(error)})
        devices = []
        discovery_ok = False
    if not check("gpu_devices_discovered_generic", discovery_ok):
        return finish(1)
    canonical_by_index.update({d.index: d.device_id for d in devices
                               if d.index is not None})
    evidence["devices_discovered"] = [d.as_dict() for d in devices]
    evidence["resources"]["before"] = [d.as_dict() for d in devices]
    baseline_used = device_used_by_index(devices)

    details = {}
    for role, slug in slugs.items():
        detail, request_detail = client.instance_detail(slug)
        state = pe.extract_state(detail, slug) if detail else None
        initial_states[slug] = state
        details[role] = detail or {}
        event("initial_state", {"role": role, "slug": slug, "state": state,
                                "cause": pe.extract_cause(detail, slug) if detail else None,
                                "transition_marker": pe.extract_transition_marker(detail, slug) if detail else None,
                                "placement_config": _placement(detail) if detail else [],
                                "eviction_enabled": _config_flag(detail or {}, "eviction_enabled"),
                                "always_on": _config_flag(detail or {}, "always_on"),
                                "request": request_detail})
    if not check("initial_states_exact_slug", all(s is not None for s in initial_states.values())):
        return finish(1)
    if not check("initial_states_unloaded_for_proof",
                 all(s == "UNLOADED" for s in initial_states.values())):
        return finish(1)
    filler_protected = (_config_flag(details["filler"], "eviction_enabled") is False
                        or _config_flag(details["filler"], "always_on") is True)
    victim_evictable = (_config_flag(details["victim"], "eviction_enabled") is True
                        and _config_flag(details["victim"], "always_on") is False)
    check("filler_config_protected", filler_protected)
    check("victim_config_evictable_not_always_on", victim_evictable)
    expected_priorities = {"filler": args.filler_priority, "victim": args.victim_priority,
                           "pressure": args.pressure_priority}
    live_priorities = {role: _priority(details[role] or {}) for role in slugs}
    event("initial_live_priorities", {"live": live_priorities,
                                      "expected": expected_priorities})
    priorities_ok = all(_priority_matches(details[role] or {}, expected_priorities[role])
                        for role in slugs)
    check("initial_live_priorities_exact", priorities_ok)
    if not (filler_protected and victim_evictable and priorities_ok):
        return finish(1)

    for role in ("filler", "victim"):
        warm = client.chat(slugs[role], "Reply with the single word: ready")
        event(role + "_warm", pe.public_result(warm))
        detail, _ = client.instance_detail(slugs[role])
        details[role] = detail or {}
        state = pe.extract_state(detail, slugs[role]) if detail else None
        event(role + "_state_after_warm", {"state": state, "placement": _placement(detail or {})})
        if not check(role + "_ready", warm["ok"] and state in READY):
            return finish(1)
    placements = {role: _placement(details[role]) for role in ("filler", "victim")}
    discovered_ids = {d.device_id for d in devices}
    placement_ok = all(p and set(p) <= discovered_ids for p in placements.values())
    if not check("placement_on_discovered_devices", placement_ok):
        return finish(1)
    target_device_id = placements["victim"][0]
    evidence["target_device_id"] = target_device_id
    same_device_filler = target_device_id in placements["filler"]
    check("protected_filler_shares_target_device", same_device_filler)
    if not same_device_filler:
        return finish(1)

    live_devices = merge_discovery(snapshot_devices(), hardware_devices)
    # Refresh used VRAM from the freshest nvidia snapshot, keep identity.
    fresh_by_index = {d.index: d for d in snapshot_devices()}
    refreshed = []
    for device in live_devices:
        fresh = fresh_by_index.get(device.index)
        refreshed.append(GpuDevice(
            endpoint_id=device.endpoint_id, device_id=device.device_id,
            index=device.index, name=device.name, backend=device.backend,
            uuid=device.uuid, total_mib=device.total_mib,
            used_mib=fresh.used_mib if fresh else device.used_mib,
            source=device.source).validate())
    evidence["resources"]["filler_victim_ready"] = [d.as_dict() for d in refreshed]
    try:
        allocations = {
            "filler": _allocation(details["filler"], placements["filler"], args.filler_vram_mib),
            "victim": _allocation(details["victim"], placements["victim"], args.victim_vram_mib),
        }
    except ValueError as error:
        event("spanning_allocation_invalid", {"error": str(error)})
        check("spanning_instance_vram_accounting", False)
        return finish(1)
    check("spanning_instance_vram_accounting", True)
    residents = [
        ResidentInstance(args.filler, args.endpoint_id, tuple(placements["filler"]),
                         allocations["filler"],
                         args.filler_priority, "READY", 0, args.parallel_slots,
                         context_capacity_tokens=args.context_tokens * args.parallel_slots,
                         always_on=True, evictable=False, idle_seconds=60),
        ResidentInstance(args.victim, args.endpoint_id, tuple(placements["victim"]),
                         allocations["victim"],
                         args.victim_priority, "READY", 0, args.parallel_slots,
                         context_capacity_tokens=args.context_tokens * args.parallel_slots,
                         always_on=False, evictable=True, idle_seconds=60),
    ]
    try:
        scheduler = Scheduler(
            refreshed, residents, reserve_mib=args.reserve_mib,
            budget_mib_by_device={(args.endpoint_id, target_device_id): args.budget_mib})
    except ValueError as error:
        event("scheduler_invalid_live_state", {"error": str(error)})
        check("scheduler_accounting_valid", False)
        return finish(1)
    check("scheduler_accounting_valid", True)
    event("scheduler_accounting_ready", scheduler.accounting())

    # Concurrent agents: two sharing the victim Instance, one on the
    # protected filler, all on the same GPU at the same time.
    streams = {}
    holders = {name: {} for name in ("victim_a", "victim_b", "filler_a")}
    first_chunks = {name: threading.Event() for name in holders}

    def stream_agent(name, slug):
        streams[name] = client.chat(
            slug, "Count slowly from 1 to 200, one number per line.",
            max_tokens=args.active_max_tokens, stream=True,
            on_first_chunk=lambda seconds, n=name: first_chunks[n].set(),
            response_holder=holders[name])

    threads = [threading.Thread(target=stream_agent, args=(name, slug), daemon=True)
               for name, slug in (("victim_a", args.victim), ("victim_b", args.victim),
                                  ("filler_a", args.filler))]
    for thread in threads:
        thread.start()
    all_first = all(first_chunks[name].wait(timeout=min(args.timeout, 60))
                    for name in first_chunks)
    check("concurrent_agents_first_chunks", all_first and all(t.is_alive() for t in threads))
    if not all_first:
        cleaned = all(pe.cancel_thread(thread, holders[name])
                      for name, thread in zip(holders, threads))
        check("timed_out_streams_cancelled_cleaned", cleaned)
        return finish(1)
    scheduler.residents[(args.endpoint_id, args.victim)].active_agents = 2
    scheduler.residents[(args.endpoint_id, args.victim)].context_used_tokens = args.context_tokens * 2
    scheduler.residents[(args.endpoint_id, args.filler)].active_agents = 1
    scheduler.residents[(args.endpoint_id, args.filler)].context_used_tokens = args.context_tokens
    event("concurrent_agents_active", scheduler.accounting())
    check("concurrent_agents_per_gpu_above_one",
          sum(r.active_agents for r in scheduler.residents.values()) >= 3)
    shared = scheduler.decide(AdmissionRequest(
        "shared-extra", args.victim, args.endpoint_id, args.victim_priority,
        vram_mib=args.victim_vram_mib, context_tokens=args.context_tokens,
        preferred_device_ids=(target_device_id,)))
    event("shared_instance_slot_decision", shared)
    check("shared_instance_slots_bounded",
          shared["decision"] == "queued" and shared["reason"] == "shared_instance_slots_full")
    pressure_request = AdmissionRequest(
        "pressure-1", args.pressure, args.endpoint_id, args.pressure_priority,
        vram_mib=args.pressure_vram_mib, context_tokens=args.context_tokens,
        preferred_device_ids=(target_device_id,), strict_affinity=True, group="pressure")
    active_decision = scheduler.enqueue(pressure_request)
    event("pressure_decision_while_victim_active", active_decision)
    check("pressure_queued_never_unloads_active",
          active_decision["decision"] == "queued"
          and active_decision["reason"] == "active_agents_protected"
          and active_decision["unload"] == [])
    victim_state, victim_detail = client.instance_state(args.victim)
    event("victim_state_while_active", {"state": victim_state, "request": victim_detail})
    check("victim_ready_while_active", victim_state in READY)
    deadline = time.monotonic() + args.timeout
    for thread in threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        cleaned = all(pe.cancel_thread(thread, holders[name])
                      for name, thread in zip(holders, threads))
        check("timed_out_streams_cancelled_cleaned", cleaned)
        check("concurrent_streams_done_protected", False)
        return finish(1)
    check("timed_out_streams_cancelled_cleaned", True)
    streams_ok = all(streams.get(name, {}).get("ok") and streams[name].get("done_seen")
                     for name in first_chunks)
    event("concurrent_streams_finished",
          {name: pe.public_result(streams.get(name, {})) for name in first_chunks})
    check("concurrent_streams_done_protected", streams_ok)
    if not streams_ok:
        return finish(1)
    scheduler.residents[(args.endpoint_id, args.victim)].active_agents = 0
    scheduler.residents[(args.endpoint_id, args.victim)].context_used_tokens = 0
    scheduler.residents[(args.endpoint_id, args.filler)].active_agents = 0
    scheduler.residents[(args.endpoint_id, args.filler)].context_used_tokens = 0
    victim_state, victim_detail = client.instance_state(args.victim)
    filler_state, _ = client.instance_state(args.filler)
    event("states_after_streams", {"victim": victim_state, "filler": filler_state})
    check("victim_idle_ready_after_done", victim_state in READY)
    check("filler_ready_after_done", filler_state in READY)

    scheduler.queues[(args.endpoint_id, target_device_id)] = [
        r for r in scheduler.queues[(args.endpoint_id, target_device_id)]
        if r.request_id != "pressure-1"]
    idle_decision = scheduler.decide(pressure_request)
    event("pressure_decision_victim_idle", idle_decision)
    unload_slugs = [item["slug"] for item in idle_decision.get("unload", [])]
    check("admission_after_idle_unload_plan",
          idle_decision["decision"] == "admit_after_unload"
          and unload_slugs == [args.victim]
          and idle_decision["device_ids"] == [target_device_id]
          and idle_decision["unload"][0]["cause"] == AKHO_CAUSE
          and idle_decision["unload"][0]["active_agents"] == 0)
    if idle_decision["decision"] != "admit_after_unload" or unload_slugs != [args.victim]:
        return finish(1)

    before_detail, _ = client.instance_detail(args.victim)
    cause_before = pe.extract_cause(before_detail, args.victim) if before_detail else None
    marker_before = pe.extract_transition_marker(before_detail, args.victim) if before_detail else None
    state_before = pe.extract_state(before_detail, args.victim) if before_detail else None
    used_before = device_used_by_index(snapshot_devices())
    evidence["resources"]["before_unload"] = [d.as_dict() for d in snapshot_devices()]
    if not check("victim_ready_immediately_before_unload", state_before in READY):
        return finish(1)
    planned = idle_decision["unload"][0]
    live_priority = _priority(before_detail or {})
    eligibility_ok = (
        _config_flag(before_detail or {}, "eviction_enabled") is True
        and _config_flag(before_detail or {}, "always_on") is False
        and _priority_matches(before_detail or {}, planned["priority"])
        and planned["priority"] < args.pressure_priority
        and planned["evictable"] is True and planned["always_on"] is False)
    event("victim_eligibility_revalidated_before_unload", {
        "priority": live_priority, "planned_priority": planned["priority"],
        "eviction_enabled": _config_flag(before_detail or {}, "eviction_enabled"),
        "always_on": _config_flag(before_detail or {}, "always_on")})
    if not check("victim_eligibility_revalidated_before_unload", eligibility_ok):
        return finish(1)
    stop_started = pe.now()
    stop_result = client.stop_instance(args.victim)
    event("akho_requested_unload", {"slug": args.victim, "cause": AKHO_CAUSE,
                                    "actor": "akho_orchestrator", "at": stop_started,
                                    "result": stop_result})
    check("unload_request_accepted", bool(stop_result.get("ok")))
    deadline = time.monotonic() + args.eviction_timeout
    state_after = None
    cause_after = None
    marker_after = None
    while time.monotonic() < deadline:
        state_after, detail = client.instance_state(args.victim)
        cause_after = detail.get("cause")
        marker_after = detail.get("transition_marker")
        if state_after == "UNLOADED":
            break
        time.sleep(args.poll_interval)
    classification = classify_transition(state_after, cause_after, AKHO_CAUSE)
    stale = bool(cause_after) and cause_after == cause_before and marker_after == marker_before
    evidence["akho_unload_evidence"] = {
        "slug": args.victim, "requested_cause": AKHO_CAUSE,
        "actor": "akho_orchestrator", "action": "management_stop",
        "state_before": state_before, "observed_state": state_after,
        "upstream_reported_cause_before": cause_before,
        "upstream_reported_cause_after": cause_after,
        "transition_marker_before": marker_before,
        "transition_marker_after": marker_after,
        "classification": classification,
        "upstream_eviction_claimed": classification == "upstream_evicted",
    }
    event("victim_state_after_unload", evidence["akho_unload_evidence"])
    check("victim_unloaded_exact_state", state_after == "UNLOADED")
    check("akho_unload_distinct_from_upstream_evicted",
          classification == "akho_requested_unload" and state_after != "EVICTED")
    check("unload_cause_not_stale", not stale)
    scheduler.apply_unload(
        args.endpoint_id, args.victim, request_priority=args.pressure_priority,
        expected_priority=planned["priority"],
        expected_evictable=planned["evictable"],
        expected_always_on=planned["always_on"])
    used_after = device_used_by_index(snapshot_devices())
    evidence["resources"]["after_unload"] = [d.as_dict() for d in snapshot_devices()]
    target_index = next(d.index for d in devices if d.device_id == target_device_id)
    drop = used_before.get(target_index, 0) - used_after.get(target_index, 0)
    evidence["vram_drop_mib_on_target"] = drop
    check("unload_frees_vram_on_target_device", drop >= 256)
    filler_state, _ = client.instance_state(args.filler)
    check("protected_filler_untouched_by_unload", filler_state in READY)
    if state_after != "UNLOADED":
        return finish(1)

    admitted = scheduler.decide(pressure_request)
    event("pressure_decision_after_unload", admitted)
    check("pressure_admitted_after_unload",
          admitted["decision"] == "admit" and admitted["device_ids"] == [target_device_id])

    pressure_results = {}
    pressure_holders = {name: {} for name in ("pressure_a", "pressure_b")}

    def pressure_agent(name):
        pressure_results[name] = client.chat(
            args.pressure, "Reply with the single word: pressure",
            response_holder=pressure_holders[name])

    pressure_threads = [threading.Thread(target=pressure_agent, args=(name,), daemon=True)
                        for name in pressure_holders]
    for thread in pressure_threads:
        thread.start()
    deadline = time.monotonic() + args.timeout
    for thread in pressure_threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in pressure_threads):
        cleaned = all(pe.cancel_thread(thread, pressure_holders[name])
                      for name, thread in zip(pressure_holders, pressure_threads))
        check("timed_out_pressure_threads_cancelled_cleaned", cleaned)
        check("pressure_concurrent_agents_succeed", False)
        return finish(1)
    check("timed_out_pressure_threads_cancelled_cleaned", True)
    event("pressure_concurrent_agents",
          {name: pe.public_result(result) for name, result in pressure_results.items()})
    check("pressure_concurrent_agents_succeed",
          len(pressure_results) == 2 and all(r.get("ok") for r in pressure_results.values()))
    pressure_detail, _ = client.instance_detail(args.pressure)
    pressure_state = pe.extract_state(pressure_detail, args.pressure) if pressure_detail else None
    pressure_placement = _placement(pressure_detail or {})
    event("pressure_state_after_request", {"state": pressure_state,
                                           "placement": pressure_placement})
    check("pressure_ready_exact_slug", pressure_state in READY)
    check("pressure_placement_affinity_target_device",
          bool(pressure_placement) and pressure_placement[0] == target_device_id)
    evidence["resources"]["pressure_ready"] = [d.as_dict() for d in snapshot_devices()]

    target_key = (args.endpoint_id, target_device_id)
    target = scheduler.devices[target_key]
    scheduler.devices[target_key] = GpuDevice(
        endpoint_id=target.endpoint_id, device_id=target.device_id,
        index=target.index, name=target.name, backend=target.backend,
        uuid=target.uuid, total_mib=target.total_mib,
        used_mib=target.used_mib + args.pressure_vram_mib,
        source=target.source).validate()
    scheduler.residents[(args.endpoint_id, args.pressure)] = ResidentInstance(
        args.pressure, args.endpoint_id, (target_device_id,),
        {target_device_id: args.pressure_vram_mib}, args.pressure_priority,
        "READY", 0, args.parallel_slots,
        context_capacity_tokens=args.context_tokens * args.parallel_slots,
        always_on=False, evictable=True, idle_seconds=60)
    reload_request = AdmissionRequest(
        "victim-reload", args.victim, args.endpoint_id, args.victim_priority,
        vram_mib=args.victim_vram_mib, context_tokens=args.context_tokens,
        preferred_device_ids=(target_device_id,), strict_affinity=True)
    reload_decision = scheduler.decide(reload_request)
    event("victim_reload_decision_under_pressure", reload_decision)
    check("victim_reload_queued_no_priority_inversion",
          reload_decision["decision"] == "queued" and reload_decision["unload"] == [])

    stop_pressure = client.stop_instance(args.pressure)
    event("pressure_stop_for_reload", {"result": stop_pressure,
                                       "cause": "exact_restore_before_victim_reload"})
    deadline = time.monotonic() + args.eviction_timeout
    pressure_state = None
    while time.monotonic() < deadline:
        pressure_state, _ = client.instance_state(args.pressure)
        if pressure_state == "UNLOADED":
            break
        time.sleep(args.poll_interval)
    check("pressure_unloaded_before_reload", pressure_state == "UNLOADED")
    scheduler.apply_unload(args.endpoint_id, args.pressure, request_priority=args.pressure_priority + 1,
                           expected_priority=args.pressure_priority,
                           expected_evictable=True, expected_always_on=False)
    reload_admitted = scheduler.decide(reload_request)
    event("victim_reload_decision_after_pressure_release", reload_admitted)
    check("victim_reload_admitted_after_release", reload_admitted["decision"] == "admit")
    reload_result = client.chat(args.victim, "Reply with the single word: reloaded")
    event("victim_reload", pe.public_result(reload_result))
    victim_detail, _ = client.instance_detail(args.victim)
    victim_state = pe.extract_state(victim_detail, args.victim) if victim_detail else None
    victim_placement = _placement(victim_detail or {})
    event("victim_state_after_reload", {"state": victim_state, "placement": victim_placement})
    check("victim_reload_ready", reload_result["ok"] and victim_state in READY)
    check("victim_reload_placement_target_device",
          bool(victim_placement) and victim_placement[0] == target_device_id)
    evidence["resources"]["after_reload"] = [d.as_dict() for d in snapshot_devices()]
    evidence["scheduler_accounting_final"] = scheduler.accounting()
    return finish(0)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Per-GPU concurrent-agent scheduling with Akho pressure orchestration.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--endpoint-id", default="local")
    parser.add_argument("--filler", required=True)
    parser.add_argument("--victim", required=True)
    parser.add_argument("--pressure", required=True)
    parser.add_argument("--status-url-template", default=os.environ.get("LLAMARACK_INSTANCE_STATUS_URL_TEMPLATE", ""))
    parser.add_argument("--stop-url-template", default=os.environ.get("LLAMARACK_INSTANCE_STOP_URL_TEMPLATE", ""))
    parser.add_argument("--hardware-url", default=os.environ.get("LLAMARACK_HARDWARE_URL", ""))
    parser.add_argument("--gateway-url", default="")
    parser.add_argument("--inference-key-env", default="LLAMARACK_INFERENCE_API_KEY")
    parser.add_argument("--management-key-env", default="LLAMARACK_MANAGEMENT_API_KEY")
    parser.add_argument("--output", default="gpu-scheduling-evidence.json")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--eviction-timeout", type=float, default=60)
    parser.add_argument("--poll-interval", type=float, default=1)
    parser.add_argument("--active-max-tokens", type=int, default=512)
    parser.add_argument("--filler-priority", type=int, default=20)
    parser.add_argument("--victim-priority", type=int, default=1)
    parser.add_argument("--pressure-priority", type=int, default=10)
    parser.add_argument("--filler-vram-mib", type=int, default=900)
    parser.add_argument("--victim-vram-mib", type=int, default=900)
    parser.add_argument("--pressure-vram-mib", type=int, default=900)
    parser.add_argument("--budget-mib", type=int, default=2400)
    parser.add_argument("--reserve-mib", type=int, default=0)
    parser.add_argument("--parallel-slots", type=int, default=2)
    parser.add_argument("--context-tokens", type=int, default=1024)
    parser.add_argument("--confirm-pressure", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    evidence, code = run_live(args)
    evidence.setdefault("finished_at", pe.now())
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(evidence, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(evidence["result"], args.output)
    return code


if __name__ == "__main__":
    sys.exit(main())
