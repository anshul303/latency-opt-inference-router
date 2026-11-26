"""Node-selection policies. Pure functions over telemetry snapshots -> easy to unit test.

Pipeline for every request:
  1. Filter: nodes that serve (task, tier). Task is a hard constraint.
     If none, fall back to a neighbouring chat tier (degrade gracefully).
  2. Pick one node with a policy:

  round_robin  -- baseline. Ignores load entirely.
  least_loaded -- fewest active+queued requests. Knows about queues, but
                  treats a 3050 and an M5 as equal and ignores memory.
  smart        -- estimates TTFT per candidate and picks the minimum:

      est_ttft = queue_wait + contention + memory_pressure

      queue_wait      requests ahead of us / batch slots * per-request service
                      time (service time = max_tokens / that model's measured
                      tok/s on that node, so a slow GPU looks "longer" for the
                      same queue depth)
      contention      a free slot still shares the GPU with the other requests
                      in the batch (prefill competes with their decode steps)
      memory_pressure node almost out of VRAM -> risk of allocation failures

All load numbers are *per model*: with llama.cpp each model is its own server
with its own batch slots, so "node is busy" is the wrong granularity -- the
4070's small model can be saturated while its vision model sits idle.
Models that are loading/draining are never candidates.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from infer_router.gen import inference_pb2 as pb

# --- tunables (constants we can justify from measurements) -------------------
DEFAULT_TPS = 30.0          # tok/s assumed before a node reports its own
CONTENTION_MS = 40.0        # extra prefill delay per co-running request
PRESSURE_MS = 2_000.0       # node nearly out of VRAM
LOW_FREE_FRACTION = 0.03    # <3% free -> allocation failures become likely

CHAT_FALLBACK = {
    pb.TIER_SMALL: (pb.TIER_SMALL, pb.TIER_MEDIUM, pb.TIER_LARGE),
    pb.TIER_MEDIUM: (pb.TIER_MEDIUM, pb.TIER_LARGE, pb.TIER_SMALL),
    pb.TIER_LARGE: (pb.TIER_LARGE, pb.TIER_MEDIUM, pb.TIER_SMALL),
}


@dataclass
class NodeView:
    """What a policy is allowed to see about a node."""
    key: str
    status: pb.NodeStatus
    inflight: dict[str, int] = field(default_factory=dict)  # router's own count, per model

    def load(self, slot: pb.ModelSlot) -> int:
        # Telemetry lags by up to one interval; our own inflight count is exact
        # for requests *we* sent. max() is correct in both directions.
        return max(slot.active + slot.queued, self.inflight.get(slot.model, 0))


def slot_for(status: pb.NodeStatus, task: int, tier: int) -> pb.ModelSlot | None:
    for slot in status.models:
        if (slot.task == task and (task != pb.TASK_CHAT or slot.tier == tier)
                and slot.state in ("ready", "")):
            return slot
    return None


Candidate = tuple[NodeView, pb.ModelSlot]


def candidates(nodes: list[NodeView], task: int, tier: int) -> tuple[int, list[Candidate]]:
    """Return (tier actually used, [(node, slot)]). Empty list if nothing serves the task."""
    tiers = CHAT_FALLBACK.get(tier, (tier,)) if task == pb.TASK_CHAT else (pb.TIER_UNSPECIFIED,)
    for t in tiers:
        c = [(n, sl) for n in nodes if (sl := slot_for(n.status, task, t))]
        if c:
            return t, c
    return tier, []


def estimate_ttft_ms(n: NodeView, slot: pb.ModelSlot, max_tokens: int) -> float:
    conc = max(slot.parallel, 1)
    load = n.load(slot)
    tps = slot.tokens_per_sec or DEFAULT_TPS
    service_ms = max_tokens / tps * 1000

    ahead = max(0, load - conc + 1)            # requests that must finish before we get a slot
    queue_ms = ahead / conc * service_ms
    contention_ms = min(load, conc) * CONTENTION_MS

    pressure_ms = 0.0
    s = n.status
    if s.vram_total_bytes:
        free = s.vram_total_bytes - s.vram_used_bytes
        if free / s.vram_total_bytes < LOW_FREE_FRACTION:
            pressure_ms = PRESSURE_MS
    return queue_ms + contention_ms + pressure_ms


class Policy:
    name = "base"

    def choose(self, cands: list[Candidate], max_tokens: int) -> Candidate:
        raise NotImplementedError


class RoundRobin(Policy):
    name = "round_robin"

    def __init__(self) -> None:
        self._counter = itertools.count()

    def choose(self, cands, max_tokens):
        cands = sorted(cands, key=lambda c: c[0].key)  # stable order
        return cands[next(self._counter) % len(cands)]


class LeastLoaded(Policy):
    name = "least_loaded"

    def __init__(self) -> None:
        self._rr = itertools.count()

    def choose(self, cands, max_tokens):
        tick = next(self._rr)  # rotate ties so equal nodes share load
        return min(enumerate(cands),
                   key=lambda ic: (ic[1][0].load(ic[1][1]), (ic[0] - tick) % len(cands)))[1]


class Smart(Policy):
    name = "smart"

    def __init__(self) -> None:
        self._rr = itertools.count()
        self.last_estimates: dict[str, float] = {}

    def choose(self, cands, max_tokens):
        tick = next(self._rr)
        est = [(estimate_ttft_ms(n, m, max_tokens), (i - tick) % len(cands), n, m)
               for i, (n, m) in enumerate(cands)]
        self.last_estimates = {n.key: e for e, _, n, _ in est}
        _, _, n, m = min(est, key=lambda x: (x[0], x[1]))
        return n, m


POLICIES = {p.name: p for p in (RoundRobin, LeastLoaded, Smart)}
