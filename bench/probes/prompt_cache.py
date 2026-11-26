"""Prompt cache: does a repeated prefix hit, and does an evicted one come back from RAM?"""
import json, sys, time, httpx
URL = sys.argv[1]
def doc(seed, n=6000):  # distinct ~n-token documents
    words = [f"w{(seed * 7919 + i * 104729) % 50000}" for i in range(n // 2)]
    return " ".join(words)
def ask(label, msgs):
    t0 = time.perf_counter()
    r = httpx.post(URL + "/v1/chat/completions", timeout=600, json={
        "messages": msgs, "max_tokens": 16, "chat_template_kwargs": {"enable_thinking": False}}).json()
    t = r["timings"]
    print(f"{label:34} prompt_n={t['prompt_n']:5} cache_n={t.get('cache_n'):5} "
          f"hit={t.get('cache_n',0)/(t.get('cache_n',0)+t['prompt_n']):.0%} "
          f"prefill={t['prompt_ms']:7.0f} ms  wall={1000*(time.perf_counter()-t0):6.0f} ms")
    return r["choices"][0]["message"]["content"]
A = [{"role": "user", "content": doc(1) + "\nWhat is the first word?"}]
ans = ask("A cold", A)
ask("A again (same prompt)", A)
ask("A + follow-up turn", A + [{"role": "assistant", "content": ans}, {"role": "user", "content": "And the last word?"}])
for s in (2, 3, 4):  # push A out of the 2 slots
    ask(f"other doc {s}", [{"role": "user", "content": doc(s) + "\nWhat is the first word?"}])
ask("A after eviction from slots", A)
