"""Dynamic placement: move GPU memory to the model that is actually in demand.

The static setup fixes which models run where. When demand shifts (everyone
suddenly wants model A, nobody touches model B), A queues on its few replicas
while B's memory sits idle. The controller fixes that:

  ADD      model M has had a queue for `sustain_s` and some node has free
           memory for another replica -> load one there.
  REPLACE  same, but the node is full: evict models that have been idle for
           `idle_s` and free enough memory for M -> unload them, load M.
  The reverse ("vice versa") needs no special rule: if demand flips back,
  the model we evicted earlier is now the one with a queue, and the model we
  added is now the idle one, so the same two rules swap them back.

Guard rails (each prevents a specific failure):
  * never evict the LAST replica of a model -> clients would get UNAVAILABLE
    for a model ListModels just told them exists
  * only evict models idle >= idle_s and loaded >= min_residency_s
    -> no thrashing: a model swapped in can't be swapped out right away
  * worth it only if the queue would take longer to drain than loading a
    replica takes (drain_ms > load_ms) -> no 3-second load to save 0.5 s
  * one action per node at a time, one pending addition per model, and a
    per-node cooldown -> re-measure before acting again
  * fit is checked against the worker's own memory estimate; the worker
    re-checks and refuses (RESOURCE_EXHAUSTED) if it would not fit

`plan()` is pure (snapshots in, actions out) so it is unit-tested without
GPUs; `PlacementController` runs it on a timer and executes the actions.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import grpc

from infer_router.gen import inference_pb2 as pb

log = logging.getLogger("placement")


@dataclass
class Config:
    sustain_s: float = 3.0         # queue must persist this long
    idle_s: float = 20.0           # a model must be idle this long to be evicted
    min_residency_s: float = 30.0  # ...and loaded at least this long
    cooldown_s: float = 10.0       # per node, after an action finishes
    headroom_mib: int = 512
    default_load_ms: float = 5000  # used before we've seen this model load anywhere
    default_tps: float = 30.0
    work_tokens: int = 160         # typical request size, for drain-time estimates

    @classmethod
    def from_settings(cls, d: dict) -> Config:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Action:
    kind: str                     # "add" | "replace"
    node: str                     # node key (address)
    model: str
    evict: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class Node:
    """What plan() sees about one worker."""
    key: str
    status: pb.NodeStatus
    inflight: dict[str, int] = field(default_factory=dict)


def _queued(n: Node, s: pb.ModelSlot) -> int:
    load = max(s.active + s.queued, n.inflight.get(s.model, 0))
    return max(0, load - s.parallel)


def pressure(nodes: list[Node]) -> dict[str, dict]:
    """Per model: requests waiting beyond the batch slots, cluster-wide."""
    out: dict[str, dict] = {}
    for n in nodes:
        for s in n.status.models:
            m = out.setdefault(s.model, {"queued": 0, "slots": 0, "replicas": 0,
                                         "tps": [], "load_ms": [], "on": set()})
            m["on"].add(n.key)           # any state: don't add where it's already loading
            if s.state != "ready":
                continue
            m["queued"] += _queued(n, s)
            m["slots"] += s.parallel
            m["replicas"] += 1
            if s.tokens_per_sec:
                m["tps"].append(s.tokens_per_sec)
            if s.load_ms:
                m["load_ms"].append(s.load_ms)
    return out


def plan(nodes: list[Node], pressured_since: dict[str, float], now: float, cfg: Config,
         busy_nodes: set[str], pending_models: set[str]) -> list[Action]:
    """Decide placement actions from current snapshots. Pure.

    pressured_since: model -> time its queue became non-empty (maintained by caller)
    busy_nodes:      nodes with an action in flight or in cooldown
    pending_models:  models with an addition already in flight
    """
    p = pressure(nodes)
    actions: list[Action] = []
    taken: set[str] = set(busy_nodes)

    # Most backed-up model first: it has the most to gain.
    for model, m in sorted(p.items(), key=lambda kv: -kv[1]["queued"]):
        if m["queued"] == 0 or model in pending_models or m["replicas"] == 0:
            continue
        if now - pressured_since.get(model, now) < cfg.sustain_s:
            continue
        tps = sum(m["tps"]) / len(m["tps"]) if m["tps"] else cfg.default_tps
        service_ms = cfg.work_tokens / tps * 1000
        drain_ms = m["queued"] / m["slots"] * service_ms
        load_ms = max(m["load_ms"]) if m["load_ms"] else cfg.default_load_ms
        if drain_ms <= load_ms:
            continue  # queue clears before a new replica could even help

        best: Action | None = None
        best_cost = None
        for n in nodes:
            if n.key in taken or n.key in m["on"]:
                continue
            spec = next((l for l in n.status.loadable if l.model == model), None)
            if spec is None:
                continue  # model file not on that machine
            need = spec.est_bytes / 2**20
            st = n.status
            free = (st.vram_total_bytes - st.vram_used_bytes) / 2**20 - cfg.headroom_mib
            reason = (f"queue {m['queued']} on {m['slots']} slots, drain ~{drain_ms / 1000:.1f}s "
                      f"> load ~{load_ms / 1000:.1f}s")
            if need <= free:
                cand, cost = Action("add", n.key, model, [], reason), 0
            else:
                # Evict idle models that have spare replicas elsewhere,
                # biggest first, until the new one fits.
                evictable = sorted(
                    (s for s in st.models
                     if s.state == "ready" and s.model != model
                     and s.active == 0 and s.queued == 0 and n.inflight.get(s.model, 0) == 0
                     and s.idle_s >= cfg.idle_s and s.age_s >= cfg.min_residency_s
                     and p[s.model]["replicas"] >= 2 and p[s.model]["queued"] == 0),
                    key=lambda s: -s.vram_bytes)
                evict, freed = [], 0.0
                for s in evictable:
                    if need <= free + freed:
                        break
                    evict.append(s.model)
                    freed += s.vram_bytes / 2**20
                if not evict or need > free + freed:
                    continue
                cand, cost = Action("replace", n.key, model, evict, reason), len(evict)
            # Prefer plain adds, then fewer evictions, then more free memory.
            key = (cost, -free)
            if best is None or key < best_cost:
                best, best_cost = cand, key
        if best:
            actions.append(best)
            taken.add(best.node)
    return actions


class PlacementController:
    """Runs plan() every tick against the router's live telemetry and executes it."""

    def __init__(self, tracker, cfg: Config, tick_s: float = 0.5, event_log: str | None = None):
        self.tracker = tracker
        self.cfg = cfg
        self.tick_s = tick_s
        self.pressured_since: dict[str, float] = {}
        self.busy_until: dict[str, float] = {}     # node -> monotonic time it is free again
        self.in_flight: dict[str, str] = {}        # node -> model being added
        self.events: list[dict] = []               # for the dashboard / experiments
        self.event_log = open(event_log, "a") if event_log else None
        self._task: asyncio.Task | None = None
        # Off = observe only. The dashboard toggles this live; in-progress
        # swaps finish either way (aborting half a swap would leave a node
        # with neither model).
        self.enabled = True

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    def _event(self, **kw) -> None:
        import json
        kw["t"] = time.time()
        self.events.append(kw)
        log.info("%s", kw)
        if self.event_log:
            self.event_log.write(json.dumps(kw) + "\n")
            self.event_log.flush()

    def _nodes(self) -> list[Node]:
        return [Node(n.addr, n.status, n.inflight) for n in self.tracker.healthy()]

    async def _loop(self) -> None:
        while True:
            try:
                if self.enabled:
                    self.step(time.monotonic())
                else:
                    self.pressured_since.clear()  # don't act on stale pressure when re-enabled
            except Exception:
                log.exception("placement step failed")
            await asyncio.sleep(self.tick_s)

    def step(self, now: float) -> list[Action]:
        nodes = self._nodes()
        p = pressure(nodes)
        for model, m in p.items():          # track how long each queue has persisted
            if m["queued"] > 0:
                self.pressured_since.setdefault(model, now)
            else:
                self.pressured_since.pop(model, None)
        busy = {k for k, t in self.busy_until.items() if t > now} | set(self.in_flight)
        actions = plan(nodes, self.pressured_since, now, self.cfg, busy,
                       set(self.in_flight.values()))
        for a in actions:
            self.in_flight[a.node] = a.model
            asyncio.create_task(self._execute(a))
        return actions

    async def _execute(self, a: Action) -> None:
        node = self.tracker.nodes[a.node]
        self._event(phase="start", action=a.kind, node=node.node_id, model=a.model,
                    evict=a.evict, reason=a.reason)
        try:
            for victim in a.evict:
                r = await node.stub.UnloadModel(pb.UnloadRequest(model=victim))
                self._event(phase="unloaded", node=node.node_id, model=victim, took_ms=r.took_ms)
            r = await node.stub.LoadModel(pb.LoadRequest(model=a.model))
            self._event(phase="loaded", node=node.node_id, model=a.model, took_ms=r.took_ms)
        except grpc.aio.AioRpcError as e:
            self._event(phase="failed", node=node.node_id, model=a.model,
                        error=f"{e.code().name}: {e.details()}")
        finally:
            self.in_flight.pop(a.node, None)
            self.busy_until[a.node] = time.monotonic() + self.cfg.cooldown_s
