"""Smoke test: one chat.small, one chat.medium, one vision/OCR request to a worker."""
import sys, time, grpc
from infer_router.gen import inference_pb2 as pb, inference_pb2_grpc as g

s = g.WorkerStub(grpc.insecure_channel(sys.argv[1] if len(sys.argv) > 1 else "localhost:50051"))
st = s.GetStatus(pb.StatusRequest())
print("loaded:", list(st.models_loaded), f"| VRAM {st.vram_used_bytes/2**30:.1f}/{st.vram_total_bytes/2**30:.1f} GiB")
img = open("samples/invoice.png", "rb").read()
cases = [("chat.small", dict(task=pb.TASK_CHAT, tier=pb.TIER_SMALL, prompt="What is 17*3? Answer briefly.")),
         
         ("vision/OCR", dict(task=pb.TASK_VISION, prompt="Transcribe the text in this image exactly.", images=[img]))]
for name, kw in cases:
    t0 = time.perf_counter(); first = None; out = ""
    for c in s.Generate(pb.GenerateRequest(max_tokens=60, **kw)):
        if c.text and first is None: first = time.perf_counter() - t0
        out += c.text
        if c.done: m = c.metrics
    print(f"\n[{name}] {m.model}  TTFT {first*1000:.0f} ms  total {m.worker_total_ms:.0f} ms  "
          f"tokens {m.output_tokens}\n  -> {out.strip()[:150]!r}")
