"""Does a slot hold more KV than its request needs, beyond what admission counts?

Hypothesis (from the 16-user sessions run, where admission said the pool had room
but llama-server ran out of cells): llama-server keeps a slot's previous prompt
until that slot's *next* prompt starts prefilling, and a long prefill on another
slot can delay that for seconds. Admission stopped counting the old request when
it finished, so for that window the pool holds more than admission thinks.

From the llama.cpp b12774 source (tools/server/server-context.cpp): idle slots
are saved to the RAM cache and cleared when a new task starts, but a slot that
has *taken* a task keeps its old cells (or a state restored from the RAM cache)
until its own prompt processing begins. Pending prompts are batched in slot-id
order, so a long prefill on a lower slot can postpone that for seconds.

Setup: own llama-server, 2 slots, unified pool of POOL tokens; slots pinned
with id_slot so the order is deterministic.
  1. A: ~5k-token prompt on slot 1, runs to completion (slot 1 keeps ~5k cells).
  2. B: ~400-token unrelated prompt on slot 1, and 5 ms later C: ~6k-token prompt
     on slot 0. Live requests need ~6.6k < POOL, so token admission admits both.
     If slot 1 keeps A's cells while slot 0's prefill fills every batch:
     5k + 6k > POOL -> overflow.
Run 1 (control): same without step 1. Run 3: C on slot 1, B on slot 0
(the long prefill on the higher slot), which shouldn't starve B.

  uv run python bench/probes/stale_slot.py > results/context/stale_slot.txt
"""
import asyncio, json, subprocess, time
from pathlib import Path
import httpx
from infer_router.worker.llama_backend import LlamaRunner, ModelSpec

POOL = 8192
TEXT = (Path(__file__).resolve().parents[1] / "workloads/corpus.txt").read_text()


async def tokens(c, s):
    return len((await c.post(f"http://127.0.0.1:{PORT}/tokenize", json={"content": s})).json()["tokens"])


async def chars_for(c, start, n_tok):
    lo, hi = 100, n_tok * 8                      # binary search a slice with ~n_tok tokens
    while hi - lo > 200:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if await tokens(c, TEXT[start:start + mid]) < n_tok else (lo, mid)
    return TEXT[start:start + lo]


async def ask(c, name, doc, delay=0.0, slot=-1):
    await asyncio.sleep(delay)
    t0 = time.perf_counter()
    r = await c.post(f"http://127.0.0.1:{PORT}/v1/chat/completions", timeout=300, json={
        "messages": [{"role": "user", "content": doc + "\n\nSummarize in one line."}],
        "max_tokens": 32, "id_slot": slot, "chat_template_kwargs": {"enable_thinking": False}})
    d = r.json()
    out = {"req": name, "status": r.status_code, "s": round(time.perf_counter() - t0, 2)}
    out.update({"prompt_n": d["timings"]["prompt_n"], "cache_n": d["timings"]["cache_n"]}
               if r.status_code == 200 else {"error": d["error"]["message"]})
    return out


async def trial(with_a: bool, long_slot: int = 0):
    spec = ModelSpec.from_catalog("qwen3-1.7b", parallel=2, ctx_pool=POOL, kv_type="q8_0",
                                  cache_ram_mib=2048)
    runner = LlamaRunner(spec)                 # only used to build the exact worker command
    global PORT
    PORT = runner.port
    cmd = runner.command()
    log = open(f"/tmp/stale-slot-{int(with_a)}-{long_slot}.log", "w")
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        async with httpx.AsyncClient() as c:
            for _ in range(120):
                try:
                    if (await c.get(f"http://127.0.0.1:{PORT}/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
            a = await chars_for(c, 10_000, 5000)
            cdoc = await chars_for(c, 200_000, 6000)
            bdoc = await chars_for(c, 400_000, 400)
            res = []
            short_slot = 1 - long_slot
            if with_a:
                res.append(await ask(c, "A", a, slot=short_slot))
            res += await asyncio.gather(ask(c, "B", bdoc, slot=short_slot),
                                        ask(c, "C", cdoc, 0.005, slot=long_slot))
            return res
    finally:
        p.terminate(); p.wait()


async def main():
    for with_a, long_slot in ((False, 0), (True, 0), (True, 1)):
        print(f"## {'with' if with_a else 'without'} a finished 5k-token request first; "
              f"long prompt on slot {long_slot} (pool {POOL})")
        for r in await trial(with_a, long_slot):
            print(json.dumps(r))


asyncio.run(main())
