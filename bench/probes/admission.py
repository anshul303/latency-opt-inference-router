"""Concurrent long prompts through the router: does token admission queue them
instead of overflowing the KV pool (which failed every request, results/context)?"""
import asyncio, json, sys, time, httpx
URL, N, WORDS = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
async def one(c, i):
    doc = " ".join(f"w{(i * 7919 + k * 104729) % 50000}" for k in range(WORDS))
    t0 = time.perf_counter()
    r = await c.post(URL + "/v1/chat/completions", timeout=600, json={
        "model": "qwen3-1.7b", "max_tokens": 64,
        "messages": [{"role": "user", "content": doc + "\nWhat is the first word?"}]})
    d = r.json()
    if r.status_code != 200:
        return {"i": i, "status": r.status_code, "error": d["error"]["message"][:160]}
    m = d["x_metrics"]
    return {"i": i, "wall_s": round(time.perf_counter() - t0, 2), "queue_ms": m["queue_wait_ms"],
            "ttft_ms": m["worker_ttft_ms"], "prompt_tokens": m.get("prompt_tokens"),
            "cached": m.get("cached_tokens"), "prefill_ms": m.get("prefill_ms")}
async def main():
    async with httpx.AsyncClient() as c:
        for r in await asyncio.gather(*[one(c, i) for i in range(N)]):
            print(json.dumps(r))
asyncio.run(main())
