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
