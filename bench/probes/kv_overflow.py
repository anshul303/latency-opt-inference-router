"""What does llama-server do when concurrent prompts exceed a unified KV pool?"""
import asyncio, json, sys, time, httpx
URL = sys.argv[1]; N = int(sys.argv[2]); PROMPT_TOK = int(sys.argv[3])
filler = "The quick brown fox jumps over the lazy dog. " * (PROMPT_TOK // 10)
async def one(c, i):
    t0 = time.perf_counter(); first = None; n = 0
    body = {"messages": [{"role": "user", "content": f"[{i}] " + filler + "\nSummarise the text above in one sentence."}],
            "max_tokens": 64, "stream": True, "chat_template_kwargs": {"enable_thinking": False}}
    try:
        async with c.stream("POST", URL + "/v1/chat/completions", json=body, timeout=600) as r:
            if r.status_code != 200:
                return {"i": i, "status": r.status_code, "body": (await r.aread()).decode()[:200]}
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line.endswith("[DONE]"): continue
                d = json.loads(line[6:])
                if "error" in d: return {"i": i, "error": d["error"]}
                ch = d.get("choices") or []
                if ch and ch[0]["delta"].get("content"):
                    first = first or time.perf_counter(); n += 1
                if d.get("timings"): tim = d["timings"]
    except Exception as e:
        return {"i": i, "exc": repr(e)[:200]}
    return {"i": i, "ttft_s": round(first - t0, 2) if first else None, "total_s": round(time.perf_counter() - t0, 2), "chunks": n}
async def main():
    async with httpx.AsyncClient() as c:
        for r in await asyncio.gather(*[one(c, i) for i in range(N)]): print(r)
asyncio.run(main())
