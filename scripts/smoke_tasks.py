"""Smoke test through the ROUTER: ListModels, then one request per capability present.

  uv run python scripts/smoke_tasks.py [router addr]

For each chat model: one plain request. For thinking-hybrid: also think=True.
For thinking-always: shows reasoning vs answer timing (TTFT vs TTFA).
For vision: an OCR request on samples/invoice.png. For embedding: 3 texts,
checks the vectors and that similar texts score higher than unrelated ones.
"""
import math
import sys
import time

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as g

s = g.RouterStub(grpc.insecure_channel(sys.argv[1] if len(sys.argv) > 1 else "localhost:50050"))
models = s.ListModels(pb.ListModelsRequest()).models
for m in models:
    print(f"{m.id:24} {m.kind:9} {','.join(m.capabilities):30} replicas={m.replicas} "
          f"slots={m.total_slots} nodes={list(m.nodes)}")


def chat(model, prompt, max_tokens=200, **kw):
    t0 = time.perf_counter()
    ttft = ttfa = None
    text = reasoning = ""
    for c in s.Generate(pb.GenerateRequest(model=model, prompt=prompt, max_tokens=max_tokens, **kw)):
        now = (time.perf_counter() - t0) * 1000
        if (c.text or c.reasoning) and ttft is None:
            ttft = now
        if c.text and ttfa is None:
            ttfa = now
        text += c.text
        reasoning += c.reasoning
        if c.done:
            m = c.metrics
    fa = f"{ttfa:.0f}" if ttfa is not None else "never (budget spent thinking)"
    print(f"  TTFT {ttft or 0:.0f} ms | TTFA {fa} ms | total {m.worker_total_ms:.0f} ms | "
          f"tokens {m.output_tokens} | reasoning {len(reasoning)} chars | routing {m.routing_ms:.3f} ms"
          f"\n  answer: {text.strip()[:120]!r}")


def cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))


for m in models:
    caps = set(m.capabilities)
    if "embedding" in caps:
        print(f"\n[{m.id}] embed")
        t0 = time.perf_counter()
        r = s.Embed(pb.EmbedRequest(model=m.id, inputs=[
            "How do I reset my password?", "Steps to change a forgotten login password",
            "The volcano erupted in 1980."]))
        v = [list(e.values) for e in r.embeddings]
        print(f"  {len(v)} x dim {len(v[0])} in {(time.perf_counter() - t0) * 1000:.0f} ms | "
              f"sim(similar)={cos(v[0], v[1]):.3f} sim(unrelated)={cos(v[0], v[2]):.3f}")
        continue
    q = "A train leaves at 3:40 pm and the trip takes 2 h 35 min. When does it arrive?"
    print(f"\n[{m.id}] chat")
    chat(m.id, q)
    if "thinking-hybrid" in caps:
        print(f"[{m.id}] chat think=True")
        chat(m.id, q, max_tokens=3000, think=True)
    if "thinking-always" in caps:
        print(f"[{m.id}] (always thinks) with a larger budget")
        chat(m.id, q, max_tokens=3000)
    if "vision" in caps:
        print(f"[{m.id}] vision/OCR")
        chat(m.id, "Transcribe the text in this image exactly.", 80,
             images=[open("samples/invoice.png", "rb").read()])

# Error paths: explicit errors, never silent substitution.
for desc, call in [
    ("unknown model", lambda: list(s.Generate(pb.GenerateRequest(model="nope", prompt="x")))),
    ("chat on embedding model", lambda: list(s.Generate(pb.GenerateRequest(
        model=next(m.id for m in models if m.kind == "embedding"), prompt="x")))),
    ("image to non-vision model", lambda: list(s.Generate(pb.GenerateRequest(
        model=next(m.id for m in models if m.kind == "chat" and "vision" not in m.capabilities),
        prompt="x", images=[b"x"])))),
]:
    try:
        call()
        print(f"\n{desc}: UNEXPECTED success")
    except grpc.RpcError as e:
        print(f"\n{desc}: {e.code().name} - {e.details()}")
    except StopIteration:
        print(f"\n{desc}: skipped (no such model loaded)")
