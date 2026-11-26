"""Prefix index + cache-aware smart policy (no GPU)."""
from infer_router.gen import inference_pb2 as pb
from infer_router.router.policy import Req, Smart, SmartNoAffinity, candidates, estimate_ttft_ms
from infer_router.router.prefix import BLOCK_CHARS, PrefixIndex, block_hashes, serialize
from test_policy import node

M = [pb.ChatMessage(role="user", content="x" * 5000)]


def test_chained_hashes_share_prefix_only():
    a = block_hashes(serialize("", M))
    b = block_hashes(serialize("", M + [pb.ChatMessage(role="assistant", content="y" * 600)]))
    assert b[:len(a)] == a[:len(a)] or b[:len(a) - 1] == a[:len(a) - 1]
    c = block_hashes(serialize("", [pb.ChatMessage(role="user", content="z" + "x" * 4999)]))
    assert c[0] != a[0]            # differs in block 0 -> nothing shared


def test_partial_block_not_counted():
    assert block_hashes("a" * (BLOCK_CHARS - 1)) == []
    assert len(block_hashes("a" * (BLOCK_CHARS * 3 + 10))) == 3


def test_index_longest_prefix_and_lru():
    idx = PrefixIndex()
    h = block_hashes("q" * BLOCK_CHARS * 10)
    idx.record("a", "m", h[:6], capacity_tokens=10_000)
    assert idx.matched_blocks("a", "m", h) == 6
    assert idx.matched_blocks("b", "m", h) == 0
    assert idx.matched_blocks("a", "other", h) == 0
    idx.record("a", "m", block_hashes("r" * BLOCK_CHARS * 4), capacity_tokens=BLOCK_CHARS * 6 // 4)
    assert idx.matched_blocks("a", "m", h) == 0   # evicted: chain broken at block 0
    idx.forget("a")
    assert idx.matched_blocks("a", "m", block_hashes("r" * BLOCK_CHARS * 4)) == 0


def slow_prefill(key, **kw):
    return node(key, ("m", {"prefill_tps": 1000.0, "ctx_pool": 32768, "max_request_ctx": 32768, **kw}))


def test_cache_affinity_wins_when_queues_equal():
    a, b = slow_prefill("a"), slow_prefill("b")
    req = Req(work_tokens=64, prompt_tokens=10_000, cached={"b": 9_500})
    assert Smart().choose(candidates([a, b], "m"), req)[0].key == "b"


def test_noaffinity_ignores_cache():
    a, b = slow_prefill("a"), slow_prefill("b")
    req = Req(work_tokens=64, prompt_tokens=10_000, cached={"b": 9_500})
    pol = SmartNoAffinity()
    picks = {pol.choose(candidates([a, b], "m"), req)[0].key for _ in range(4)}
    assert picks == {"a", "b"}     # a tie broken by rotation: cache doesn't matter


def test_queue_beats_affinity_when_cached_node_is_swamped():
    # b holds the prefix but has 12 queued on 4 slots of 1000-token answers at 50 tok/s
    a = slow_prefill("a")
    b = slow_prefill("b", active=4, queued=12)
    req = Req(work_tokens=1000, prompt_tokens=2_000, cached={"b": 2_000})
    assert Smart().choose(candidates([a, b], "m"), req)[0].key == "a"


def test_fast_prefill_machine_preferred_for_long_prompts():
    fast = node("fast", ("m", {"prefill_tps": 6000.0}))
    slow = node("slow", ("m", {"prefill_tps": 800.0, "tokens_per_sec": 120.0}))
    req = Req(work_tokens=64, prompt_tokens=20_000)
    assert Smart().choose(candidates([fast, slow], "m"), req)[0].key == "fast"


def test_replica_with_too_small_context_is_filtered():
    small = node("small", ("m", {"max_request_ctx": 8192}))
    big = node("big", ("m", {"max_request_ctx": 32768}))
    assert [n.key for n, _ in candidates([small, big], "m", 20_000)] == ["big"]


def test_kv_full_adds_wait():
    free = slow_prefill("free")
    full = slow_prefill("full", ctx_reserved=32_000)
    req = Req(work_tokens=256, prompt_tokens=2_000)
    sf, = [s for n, s in candidates([free], "m")]
    sb, = [s for n, s in candidates([full], "m")]
    assert estimate_ttft_ms(full, sb, req) > estimate_ttft_ms(free, sf, req)
