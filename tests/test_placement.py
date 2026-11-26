"""Placement planner: when to add/replace replicas, and the guard rails."""
from infer_router.gen import inference_pb2 as pb
from infer_router.router.placement import Config, Node, plan

GB = 1 << 30
MB = 1 << 20
CFG = Config(sustain_s=3, idle_s=20, min_residency_s=30, headroom_mib=512,
             default_load_ms=3000, work_tokens=160)


def slot(model, *, parallel=4, active=0, queued=0, tps=100.0, state="ready",
         vram=3 * GB, idle=0.0, age=600.0, load_ms=3000):
    return pb.ModelSlot(model=model, kind="chat", parallel=parallel, active=active, queued=queued,
                        tokens_per_sec=tps, state=state, vram_bytes=vram, idle_s=idle,
                        age_s=age, load_ms=load_ms)


def node(key, slots, used=6 * GB, total=8 * GB, loadable=("hot", "cold")):
    st = pb.NodeStatus(node_id=key, vram_total_bytes=total, vram_used_bytes=used, models=slots,
                       loadable=[pb.LoadableModel(model=m, est_bytes=3 * GB, parallel=4)
                                 for m in loadable])
    return Node(key, st)


HOT = slot("hot", active=4, queued=12)  # 12 waiting on 4 slots: drain ~4.8 s > load 3 s


def run(nodes, since=0.0, now=10.0, busy=(), pending=()):
    return plan(nodes, {"hot": since}, now, CFG, set(busy), set(pending))


def test_adds_replica_where_memory_is_free():
    acts = run([node("a", [HOT]), node("b", [], used=1 * GB)])
    assert [(x.kind, x.node, x.model, x.evict) for x in acts] == [("add", "b", "hot", [])]


def test_replaces_idle_model_that_has_another_replica():
    a = node("a", [HOT, slot("cold", idle=999)])
    b = node("b", [slot("cold", idle=999)])
    acts = run([a, b])
    assert [(x.kind, x.node, x.evict) for x in acts] == [("replace", "b", ["cold"])]


def test_never_evicts_last_replica():
    a = node("a", [HOT])
    b = node("b", [slot("cold", idle=999)])       # the only "cold" replica
    assert run([a, b]) == []


def test_does_not_evict_recently_used_or_freshly_loaded():
    base = [node("a", [HOT, slot("cold", idle=999)])]
    assert run(base + [node("b", [slot("cold", idle=5)])]) == []           # idle too short
    assert run(base + [node("b", [slot("cold", idle=999, age=10)])]) == []  # just loaded


def test_needs_sustained_queue():
    nodes = [node("a", [HOT]), node("b", [], used=1 * GB)]
    assert run(nodes, since=9.0, now=10.0) == []   # queue only 1 s old


def test_short_queue_not_worth_a_load():
    # 2 waiting on 4 slots drains in ~0.8 s; loading takes 3 s -> don't bother.
    nodes = [node("a", [slot("hot", active=4, queued=2)]), node("b", [], used=1 * GB)]
    assert run(nodes) == []


def test_skips_busy_nodes_and_pending_models():
    nodes = [node("a", [HOT]), node("b", [], used=1 * GB)]
    assert run(nodes, busy={"b"}) == []
    assert run(nodes, pending={"hot"}) == []


def test_skips_nodes_without_the_model_file():
    nodes = [node("a", [HOT]), node("b", [], used=1 * GB, loadable=("cold",))]
    assert run(nodes) == []


def test_does_not_add_where_it_is_already_loading():
    nodes = [node("a", [HOT]), node("b", [slot("hot", state="loading")], used=1 * GB)]
    assert run(nodes) == []


def test_prefers_free_memory_over_eviction():
    a = node("a", [HOT, slot("cold", idle=999)])
    full = node("full", [slot("cold", idle=999)])
    free = node("free", [], used=1 * GB)
    acts = run([a, full, free])
    assert [(x.kind, x.node) for x in acts] == [("add", "free")]


def test_reverse_swap_uses_the_same_rules():
    # After the swap: demand flipped. "cold" is now backed up; the "hot" replica
    # we added on b is idle and a still has one -> swap back.
    a = node("a", [slot("hot", idle=999), slot("cold", active=4, queued=12)])
    b = node("b", [slot("hot", idle=999, age=120)])
    acts = plan([a, b], {"cold": 0.0}, 10.0, CFG, set(), set())
    assert [(x.kind, x.node, x.model, x.evict) for x in acts] == [("replace", "b", "cold", ["hot"])]
