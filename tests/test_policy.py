"""Unit tests for routing logic -- no GPU, no network, just telemetry snapshots."""
from infer_router.gen import inference_pb2 as pb
from infer_router.router.classifier import classify
from infer_router.router.policy import (
    LeastLoaded, NodeView, RoundRobin, Smart, candidates, estimate_ttft_ms,
)

GB = 1 << 30
SMALL = (pb.TASK_CHAT, pb.TIER_SMALL, "qwen3-1.7b")
MED = (pb.TASK_CHAT, pb.TIER_MEDIUM, "gemma3-4b")
VISION = (pb.TASK_VISION, pb.TIER_UNSPECIFIED, "qwen3-vl-2b")


def node(key, *slots, vram_total=8 * GB, vram_used=3 * GB, inflight=None):
    """slots: (task, tier, model) or (task, tier, model, dict(overrides))."""
    ms = []
    for s in slots:
        task, tier, model, *rest = s
        kw = dict(parallel=4, active=0, queued=0, tokens_per_sec=50.0, state="ready")
        kw.update(rest[0] if rest else {})
        ms.append(pb.ModelSlot(task=task, tier=tier, model=model, **kw))
    st = pb.NodeStatus(node_id=key, vram_total_bytes=vram_total, vram_used_bytes=vram_used,
                       models=ms)
    return NodeView(key, st, inflight or {})


def keys(cands):
    return [n.key for n, _ in cands]


# ---------------------------------------------------------------- filtering
def test_task_is_a_hard_constraint():
    _, c = candidates([node("a", SMALL), node("b", VISION)], pb.TASK_VISION, pb.TIER_UNSPECIFIED)
    assert keys(c) == ["b"]


def test_tier_falls_back_when_missing():
    tier, c = candidates([node("a", SMALL, MED)], pb.TASK_CHAT, pb.TIER_LARGE)
    assert tier == pb.TIER_MEDIUM and c[0][1].model == "gemma3-4b"


def test_no_candidates_for_unserved_task():
    _, c = candidates([node("a", SMALL)], pb.TASK_VISION, pb.TIER_UNSPECIFIED)
    assert c == []


def test_loading_or_draining_model_is_never_a_candidate():
    loading = node("loading", (*SMALL, {"state": "loading"}))
    draining = node("draining", (*SMALL, {"state": "draining"}))
    _, c = candidates([loading, draining, node("ok", SMALL)], pb.TASK_CHAT, pb.TIER_SMALL)
    assert keys(c) == ["ok"]


# ---------------------------------------------------------------- load is per model
def test_load_is_per_model_not_per_node():
    # Node a: small model saturated, vision idle. Vision requests must not care.
    a = node("a", (*SMALL, {"active": 4, "queued": 6}), VISION)
    b = node("b", VISION, (*SMALL, {"active": 0}))
    _, c = candidates([a, b], pb.TASK_VISION, pb.TIER_UNSPECIFIED)
    ests = {n.key: estimate_ttft_ms(n, s, 64) for n, s in c}
    assert ests["a"] == ests["b"]


def test_inflight_covers_stale_telemetry():
    a = node("a", SMALL, inflight={"qwen3-1.7b": 6})
    assert a.load(a.status.models[0]) == 6


# ---------------------------------------------------------------- policies
def test_round_robin_cycles_ignoring_load():
    nodes = [node("a", (*SMALL, {"queued": 10})), node("b", SMALL)]
    _, c = candidates(nodes, pb.TASK_CHAT, pb.TIER_SMALL)
    rr = RoundRobin()
    assert [rr.choose(c, 64)[0].key for _ in range(4)] == ["a", "b", "a", "b"]


def test_least_loaded_avoids_queue():
    nodes = [node("a", (*SMALL, {"active": 4, "queued": 3})), node("b", (*SMALL, {"active": 1}))]
    _, c = candidates(nodes, pb.TASK_CHAT, pb.TIER_SMALL)
    assert LeastLoaded().choose(c, 64)[0].key == "b"


def test_smart_prefers_fast_node_at_equal_queue():
    slow = node("slow", (*SMALL, {"active": 4, "queued": 2, "tokens_per_sec": 20}))
    fast = node("fast", (*SMALL, {"active": 4, "queued": 2, "tokens_per_sec": 80}))
    _, c = candidates([slow, fast], pb.TASK_CHAT, pb.TIER_SMALL)
    assert Smart().choose(c, 128)[0].key == "fast"


def test_smart_uses_batch_width():
    # Same load of 4: "wide" has 8 slots (no queue), "narrow" has 2 (2 queued).
    wide = node("wide", (*SMALL, {"parallel": 8, "active": 4}))
    narrow = node("narrow", (*SMALL, {"parallel": 2, "active": 2, "queued": 2}))
    _, c = candidates([narrow, wide], pb.TASK_CHAT, pb.TIER_SMALL)
    assert Smart().choose(c, 128)[0].key == "wide"


def test_smart_avoids_node_out_of_vram():
    full = node("full", SMALL, vram_used=int(7.9 * GB))
    ok = node("ok", (*SMALL, {"active": 1}))
    _, c = candidates([full, ok], pb.TASK_CHAT, pb.TIER_SMALL)
    assert Smart().choose(c, 64)[0].key == "ok"


def test_smart_spreads_ties():
    _, c = candidates([node("a", SMALL), node("b", SMALL)], pb.TASK_CHAT, pb.TIER_SMALL)
    s = Smart()
    assert {s.choose(c, 64)[0].key for _ in range(4)} == {"a", "b"}


# ---------------------------------------------------------------- classifier
def test_classifier_tiers():
    assert classify("What is the capital of France?").tier == pb.TIER_SMALL
    assert classify("Explain how a hash map works.").tier == pb.TIER_MEDIUM
    assert classify("Design a rate limiter and compare the trade-offs of token bucket "
                    "vs sliding window. Implement it in Python.").tier == pb.TIER_LARGE
