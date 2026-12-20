"""DF-048: Consumer <=70B MoE expert placement vs adaptive GPU/RAM/SSD cache benchmark."""

from __future__ import annotations

import os
import tempfile
import time
from collections import Counter, OrderedDict
from collections.abc import Sequence
from typing import Any


def simulate_expert_cache_policy(
    trace_expert_ids: Sequence[int],
    *,
    expert_size_bytes: int,
    fast_tier_slots: int,
    ram_tier_slots: int = 0,
    policy: str = "lru",
) -> dict[str, Any]:
    """Compare fixed expert placement vs adaptive LRU/LFU caching on bytes transferred and hit rate."""
    if policy not in {"fixed", "lru", "lfu"}:
        raise ValueError("policy must be one of: fixed, lru, lfu")
    if fast_tier_slots < 0 or ram_tier_slots < 0 or expert_size_bytes <= 0:
        raise ValueError("slot counts must be >= 0 and expert_size_bytes must be > 0")

    total = len(trace_expert_ids)
    fast_hits = ram_hits = ssd_misses = 0
    bytes_transferred = 0

    if policy == "fixed":
        pinned_fast = set(range(fast_tier_slots))
        pinned_ram = set(range(fast_tier_slots, fast_tier_slots + ram_tier_slots))
        for eid in trace_expert_ids:
            if eid in pinned_fast:
                fast_hits += 1
            elif eid in pinned_ram:
                ram_hits += 1
                bytes_transferred += expert_size_bytes
            else:
                ssd_misses += 1
                bytes_transferred += expert_size_bytes
    elif policy == "lru":
        fast: OrderedDict[int, None] = OrderedDict()
        ram: OrderedDict[int, None] = OrderedDict()
        for eid in trace_expert_ids:
            if eid in fast:
                fast_hits += 1
                fast.move_to_end(eid)
            elif eid in ram:
                ram_hits += 1
                bytes_transferred += expert_size_bytes
                ram.pop(eid)
                if fast_tier_slots > 0:
                    if len(fast) >= fast_tier_slots:
                        evicted, _ = fast.popitem(last=False)
                        if ram_tier_slots > 0:
                            ram[evicted] = None
                    fast[eid] = None
            else:
                ssd_misses += 1
                bytes_transferred += expert_size_bytes
                if fast_tier_slots > 0:
                    if len(fast) >= fast_tier_slots:
                        evicted, _ = fast.popitem(last=False)
                        if ram_tier_slots > 0:
                            if len(ram) >= ram_tier_slots:
                                ram.popitem(last=False)
                            ram[evicted] = None
                    fast[eid] = None
    else:  # lfu
        freq: Counter[int] = Counter()
        fast_set: set[int] = set()
        ram_set: set[int] = set()
        for eid in trace_expert_ids:
            freq[eid] += 1
            if eid in fast_set:
                fast_hits += 1
            elif eid in ram_set:
                ram_hits += 1
                bytes_transferred += expert_size_bytes
                if fast_tier_slots > 0:
                    victim = min(fast_set, key=lambda x: (freq[x], x))
                    if freq[eid] >= freq[victim]:
                        fast_set.remove(victim)
                        ram_set.remove(eid)
                        fast_set.add(eid)
                        ram_set.add(victim)
            else:
                ssd_misses += 1
                bytes_transferred += expert_size_bytes
                if fast_tier_slots > 0:
                    if len(fast_set) < fast_tier_slots:
                        fast_set.add(eid)
                    else:
                        victim = min(fast_set, key=lambda x: (freq[x], x))
                        if freq[eid] >= freq[victim]:
                            fast_set.remove(victim)
                            fast_set.add(eid)
                            if ram_tier_slots > 0:
                                if len(ram_set) >= ram_tier_slots:
                                    r_victim = min(ram_set, key=lambda x: (freq[x], x))
                                    ram_set.remove(r_victim)
                                ram_set.add(victim)

    hit_rate = fast_hits / total if total else 0.0
    return {
        "policy": policy,
        "requests": total,
        "fast_hits": fast_hits,
        "ram_hits": ram_hits,
        "ssd_misses": ssd_misses,
        "fast_hit_rate": round(hit_rate, 6),
        "bytes_transferred": bytes_transferred,
        "numerical_equivalence": "exact_expert_weights_unchanged",
        "timing_source": "simulated_tier_model",
    }


def measure_local_ram_ssd_read_ms(payload_bytes: int = 1024 * 1024) -> dict[str, Any]:
    """Measure real RAM copy vs unbuffered-style temp file read latency locally (no GPU claim)."""
    data = os.urandom(payload_bytes)
    t0 = time.perf_counter()
    ram_copy = bytes(bytearray(data))
    ram_ms = (time.perf_counter() - t0) * 1000.0
    assert len(ram_copy) == payload_bytes

    with tempfile.NamedTemporaryFile(delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.seek(0)
        t1 = time.perf_counter()
        disk_data = tmp.read()
        ssd_ms = (time.perf_counter() - t1) * 1000.0
    assert disk_data == data

    return {
        "payload_bytes": payload_bytes,
        "ram_read_ms": round(ram_ms, 4),
        "local_disk_read_ms": round(ssd_ms, 4),
        "timing_source": "measured_local_ram_disk",
        "gpu_tier_status": "not_measured",
    }
