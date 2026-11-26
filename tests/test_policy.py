"""Unit tests for replica selection -- no GPU, no network, just telemetry snapshots."""
from infer_router.gen import inference_pb2 as pb
from infer_router.router.policy import (
    LeastLoaded, NodeView, RoundRobin, Smart, candidates, estimate_ttft_ms,
)

GB = 1 << 30


def node(key, *models, vram_total=8 * GB, vram_used=3 * GB, inflight=None):
    """models: "name" or ("name", {overrides})."""
    slots = []
    for m in models:
        name, kw = (m, {}) if isinstance(m, str) else m
        base = dict(kind="chat", parallel=4, active=0, queued=0, tokens_per_sec=50.0, state="ready")
        base.update(kw)
        slots.append(pb.ModelSlot(model=name, **base))
    st = pb.NodeStatus(node_id=key, vram_total_bytes=vram_total, vram_used_bytes=vram_used,
                       models=slots)
    return NodeView(key, st, inflight or {})


def keys(cands):
    return [n.key for n, _ in cands]


# ---------------------------------------------------------------- filtering
def test_only_replicas_of_requested_model():
    nodes = [node("a", "qwen3-1.7b"), node("b", "gemma3-4b"), node("c", "qwen3-1.7b", "gemma3-4b")]
    assert keys(candidates(nodes, "qwen3-1.7b")) == ["a", "c"]


def test_unknown_model_has_no_candidates():
    assert candidates([node("a", "qwen3-1.7b")], "nope") == []


def test_loading_or_draining_replica_is_never_a_candidate():
    nodes = [node("loading", ("qwen3-1.7b", {"state": "loading"})),
             node("draining", ("qwen3-1.7b", {"state": "draining"})),
             node("ok", "qwen3-1.7b")]
    assert keys(candidates(nodes, "qwen3-1.7b")) == ["ok"]


# ---------------------------------------------------------------- load is per replica
def test_load_is_per_model_not_per_node():
    # Node a's chat model is saturated; its embedding model is idle.
    a = node("a", ("qwen3-1.7b", {"active": 4, "queued": 6}), ("emb", {"kind": "embedding"}))
    b = node("b", ("emb", {"kind": "embedding"}))
    ests = {n.key: estimate_ttft_ms(n, s, 64) for n, s in candidates([a, b], "emb")}
    assert ests["a"] == ests["b"]


def test_inflight_covers_stale_telemetry():
    a = node("a", "qwen3-1.7b", inflight={"qwen3-1.7b": 6})
    assert a.load(a.status.models[0]) == 6


# ---------------------------------------------------------------- policies
def test_round_robin_cycles_ignoring_load():
    c = candidates([node("a", ("m", {"queued": 10})), node("b", "m")], "m")
    rr = RoundRobin()
    assert [rr.choose(c, 64)[0].key for _ in range(4)] == ["a", "b", "a", "b"]


def test_least_loaded_avoids_queue():
    c = candidates([node("a", ("m", {"active": 4, "queued": 3})), node("b", ("m", {"active": 1}))], "m")
    assert LeastLoaded().choose(c, 64)[0].key == "b"


def test_smart_prefers_fast_replica_at_equal_queue():
    c = candidates([node("slow", ("m", {"active": 4, "queued": 2, "tokens_per_sec": 20})),
                    node("fast", ("m", {"active": 4, "queued": 2, "tokens_per_sec": 80}))], "m")
    assert Smart().choose(c, 128)[0].key == "fast"


def test_smart_uses_batch_width():
    # Same load of 4: "wide" has 8 slots (no queue), "narrow" has 2 (2 queued).
    # least_loaded sees a tie; smart sees that only "narrow" makes us wait.
    c = candidates([node("narrow", ("m", {"parallel": 2, "active": 2, "queued": 2})),
                    node("wide", ("m", {"parallel": 8, "active": 4}))], "m")
    assert Smart().choose(c, 128)[0].key == "wide"


def test_smart_weighs_request_size():
    # Longer requests make an existing queue cost more, so the bias toward the
    # empty-but-slow replica grows with work size.
    busy_fast = node("busy_fast", ("m", {"parallel": 1, "active": 1, "tokens_per_sec": 100}))
    idle_slow = node("idle_slow", ("m", {"parallel": 1, "tokens_per_sec": 20}))
    c = candidates([busy_fast, idle_slow], "m")
    assert estimate_ttft_ms(busy_fast, c[0][1], 32) < estimate_ttft_ms(busy_fast, c[0][1], 512)


def test_smart_avoids_node_out_of_vram():
    c = candidates([node("full", "m", vram_used=int(7.9 * GB)), node("ok", ("m", {"active": 1}))], "m")
    assert Smart().choose(c, 64)[0].key == "ok"


def test_smart_spreads_ties():
    c = candidates([node("a", "m"), node("b", "m")], "m")
    s = Smart()
    assert {s.choose(c, 64)[0].key for _ in range(4)} == {"a", "b"}
