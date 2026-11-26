"""Token admission in LlamaRunner: slots AND KV pool room, FIFO, cancel-safe."""
import asyncio
from pathlib import Path

import pytest

from infer_router.worker.llama_backend import LlamaRunner, ModelSpec


def runner(parallel=4, pool=1000, kind="chat") -> LlamaRunner:
    return LlamaRunner(ModelSpec("m", Path("/x"), None, kind, None, {}, {}, parallel, pool))


async def started(coro_fn, *args):
    t = asyncio.create_task(coro_fn(*args))
    await asyncio.sleep(0)
    return t


@pytest.mark.asyncio
async def test_admits_within_pool_and_queues_overflow():
    r = runner(pool=1000)
    await r.acquire(600)
    t = await started(r.acquire, 600)          # 1200 > 1000: must wait
    assert not t.done() and r.queued == 1 and r.reserved == 600
    r.release(600)
    await asyncio.wait_for(t, 1)
    assert r.reserved == 600 and r.active == 1 and r.queued == 0


@pytest.mark.asyncio
async def test_fifo_big_request_not_starved():
    r = runner(pool=1000)
    await r.acquire(500)
    big = await started(r.acquire, 900)        # waits for room
    small = await started(r.acquire, 100)      # would fit now, but must not jump the queue
    assert not big.done() and not small.done()
    r.release(500)
    await asyncio.wait_for(big, 1)
    await asyncio.wait_for(small, 1)
    assert r.reserved == 1000 and r.active == 2


@pytest.mark.asyncio
async def test_slot_limit_applies_even_with_room():
    r = runner(parallel=1, pool=10_000)
    await r.acquire(10)
    t = await started(r.acquire, 10)
    assert not t.done()
    r.release(10)
    await asyncio.wait_for(t, 1)


@pytest.mark.asyncio
async def test_cancel_while_waiting_unblocks_next():
    r = runner(pool=1000)
    await r.acquire(800)
    head = await started(r.acquire, 900)
    nxt = await started(r.acquire, 100)
    head.cancel()                               # leaving the head of the queue...
    await asyncio.sleep(0)
    await asyncio.wait_for(nxt, 1)              # ...lets the next one in (800+100 fits)
    assert r.reserved == 900 and r.queued == 0 and r.active == 2


@pytest.mark.asyncio
async def test_cancel_after_admission_returns_tokens():
    r = runner(pool=1000)
    t = asyncio.create_task(r.acquire(400))
    t.cancel()                                  # cancelled before it ran
    with pytest.raises(asyncio.CancelledError):
        await t
    assert r.reserved == 0 and r.active == 0 and r.queued == 0


@pytest.mark.asyncio
async def test_embedding_ignores_pool():
    r = runner(parallel=2, pool=100, kind="embedding")
    await r.acquire(10_000)
    await r.acquire(10_000)
    assert r.active == 2


# --- one prompt in prefill at a time (bench/probes/stale_slot.py) ---------------

def sse(*texts):
    import json as _j
    body = "".join(f"data: {_j.dumps({'choices': [{'delta': {'content': t}}]})}\n\n" for t in texts)
    return body + 'data: {"choices": [], "timings": {"prompt_n": 10, "cache_n": 0}}\n\ndata: [DONE]\n\n'


def mock(r: LlamaRunner, handler):
    import httpx
    r._http = httpx.AsyncClient(base_url="http://t", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_second_prompt_waits_for_first_token():
    import httpx
    r = runner()
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(200, text=sse("a", "b"))
    mock(r, handler)
    g1, g2 = r.generate("p1", 8), r.generate("p2", 8)
    assert (await anext(g1)) == {"text": "a"}       # g1's first token: its prefill is done
    t2 = asyncio.create_task(anext(g2))
    await asyncio.wait_for(t2, 1)                    # so g2 may now be sent
    assert len(sent) == 2
    await g1.aclose(); await g2.aclose()


@pytest.mark.asyncio
async def test_blocked_until_first_prompt_produces_output():
    import httpx
    r = runner()
    gate = asyncio.Event()
    calls = []

    async def slow_stream():
        await gate.wait()                             # "prefilling"
        yield sse("x").encode()

    def handler(req):
        calls.append(req)
        return httpx.Response(200, content=slow_stream())
    mock(r, handler)
    g1, g2 = r.generate("p1", 8), r.generate("p2", 8)
    t1 = asyncio.create_task(anext(g1))
    t2 = asyncio.create_task(anext(g2))
    await asyncio.sleep(0.05)
    assert len(calls) == 1                            # second prompt not sent during prefill
    gate.set()
    await asyncio.wait_for(asyncio.gather(t1, t2), 1)
    assert len(calls) == 2
    await g1.aclose(); await g2.aclose()


@pytest.mark.asyncio
async def test_prefill_lock_released_on_error():
    import httpx
    r = runner()
    mock(r, lambda req: httpx.Response(500, text="boom"))
    with pytest.raises(RuntimeError):
        async for _ in r.generate("p", 8):
            pass
    assert not r._prefill.locked()
