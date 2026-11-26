"""Replica-selection policies. Pure functions over telemetry snapshots -> easy to unit test.

The client names the model. The router's job:
  1. Filter: nodes running a READY replica of that model (loading/draining
     replicas are never candidates).
  2. Pick one replica with a policy:

  round_robin  -- baseline. Ignores load entirely.
  least_loaded -- fewest active+queued requests on that model's replica.
                  Knows about queues, but treats a 1-slot replica on a 3050
                  the same as an 8-slot replica on an M5.
  smart        -- estimates time-to-first-token per replica, picks the minimum:

      est_ttft = queue_wait + prefill + contention + memory_pressure

      queue_wait      requests ahead of us / batch slots * service time
                      (service time = request's work tokens / that replica's
                      measured tok/s -- so a slow GPU or a narrow batch looks
                      "longer" for the same queue depth), plus one service time
                      if the replica's KV pool has no room for us right now
      prefill         prompt tokens NOT expected in that replica's prompt cache
                      / its measured prefill tok/s. With long prompts this is
                      most of TTFT, and it differs a lot between machines.
                      Cache affinity falls out of this term: a replica holding
                      the conversation's prefix has little left to prefill, but
                      still loses if its queue costs more than recomputing.
      contention      a free slot still shares the GPU with the other requests
                      in the batch (our prefill competes with their decode)
      memory_pressure node almost out of VRAM -> allocation failures likely
  smart_noaffinity -- smart without the cache term (to measure affinity alone)

"Work tokens" = max_tokens for chat (output length), or estimated input
tokens for embeddings (embedding cost scales with input size).

Load is per replica, not per node: the 4070's chat model can be saturated
while its embedding model sits idle.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from infer_router.gen import inference_pb2 as pb

# --- tunables -----------------------------------------------------------------
DEFAULT_TPS = 30.0          # tok/s assumed before a replica reports its own
DEFAULT_PREFILL_TPS = 2000.0  # prompt tok/s assumed before a replica reports its own
CONTENTION_MS = 40.0        # extra prefill delay per co-running request
PRESSURE_MS = 2_000.0       # node nearly out of VRAM
LOW_FREE_FRACTION = 0.03    # <3% free -> allocation failures become likely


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


Candidate = tuple[NodeView, pb.ModelSlot]


@dataclass
class Req:
    """What a policy knows about the request being placed."""
    work_tokens: int                 # max_tokens (chat) / input tokens (embedding)
    prompt_tokens: int = 0           # router's estimate (no tokenizer here)
    cached: dict[str, int] = field(default_factory=dict)  # node key -> expected cached tokens

    @property
    def need(self) -> int:
        return self.prompt_tokens + self.work_tokens


def as_req(r: Req | int) -> Req:
    return r if isinstance(r, Req) else Req(work_tokens=r)


def replica(status: pb.NodeStatus, model: str) -> pb.ModelSlot | None:
    for slot in status.models:
        if slot.model == model and slot.state == "ready":
            return slot
    return None


def candidates(nodes: list[NodeView], model: str, need_tokens: int = 0) -> list[Candidate]:
    """Ready replicas of `model` whose per-request context limit fits the request
    (0 = replica doesn't report a limit). Machines can have different limits."""
    return [(n, s) for n in nodes if (s := replica(n.status, model))
            and (not need_tokens or not s.max_request_ctx or need_tokens <= s.max_request_ctx)]


def estimate_ttft_ms(n: NodeView, slot: pb.ModelSlot, req: Req | int,
                     use_cache: bool = True) -> float:
    req = as_req(req)
    conc = max(slot.parallel, 1)
    load = n.load(slot)
    tps = slot.tokens_per_sec or DEFAULT_TPS
    service_ms = req.work_tokens / tps * 1000

    ahead = max(0, load - conc + 1)            # requests that must finish before we get a slot
    queue_ms = ahead / conc * service_ms
    if slot.ctx_pool and slot.ctx_reserved + req.need > slot.ctx_pool:
        queue_ms += service_ms                 # must wait for KV room as well
    contention_ms = min(load, conc) * CONTENTION_MS

    cached = req.cached.get(n.key, 0) if use_cache else 0
    uncached = max(0, req.prompt_tokens - cached)
    prefill_ms = uncached / (slot.prefill_tps or DEFAULT_PREFILL_TPS) * 1000

    pressure_ms = 0.0
    s = n.status
    if s.vram_total_bytes:
        free = s.vram_total_bytes - s.vram_used_bytes
        if free / s.vram_total_bytes < LOW_FREE_FRACTION:
            pressure_ms = PRESSURE_MS
    return queue_ms + prefill_ms + contention_ms + pressure_ms


class Policy:
    name = "base"

    def choose(self, cands: list[Candidate], work_tokens: int) -> Candidate:
        raise NotImplementedError


class RoundRobin(Policy):
    name = "round_robin"

    def __init__(self) -> None:
        self._counter = itertools.count()

    def choose(self, cands, work_tokens):
        cands = sorted(cands, key=lambda c: c[0].key)  # stable order
        return cands[next(self._counter) % len(cands)]


class LeastLoaded(Policy):
    name = "least_loaded"

    def __init__(self) -> None:
        self._rr = itertools.count()

    def choose(self, cands, work_tokens):
        tick = next(self._rr)  # rotate ties so equal replicas share load
        return min(enumerate(cands),
                   key=lambda ic: (ic[1][0].load(ic[1][1]), (ic[0] - tick) % len(cands)))[1]


class Smart(Policy):
    name = "smart"
    use_cache = True

    def __init__(self) -> None:
        self._rr = itertools.count()

    def choose(self, cands, work_tokens):
        req = as_req(work_tokens)
        tick = next(self._rr)
        est = [(estimate_ttft_ms(n, s, req, self.use_cache), (i - tick) % len(cands), n, s)
               for i, (n, s) in enumerate(cands)]
        _, _, n, s = min(est, key=lambda x: (x[0], x[1]))
        return n, s


class SmartNoAffinity(Smart):
    name = "smart_noaffinity"
    use_cache = False


POLICIES = {p.name: p for p in (RoundRobin, LeastLoaded, Smart, SmartNoAffinity)}
