"""M1 smoke test: hit one worker directly, print status + a streamed answer."""
import sys, time, grpc
from infer_router.gen import inference_pb2 as pb, inference_pb2_grpc as pb_grpc

target = sys.argv[1] if len(sys.argv) > 1 else "localhost:50051"
stub = pb_grpc.WorkerStub(grpc.insecure_channel(target))
print("STATUS:", stub.GetStatus(pb.StatusRequest()), sep="\n")
t0 = time.perf_counter(); first = None
for c in stub.Generate(pb.GenerateRequest(request_id="smoke", prompt="Explain gRPC in one sentence.",
                                          max_tokens=60, tier=pb.TIER_SMALL, task=pb.TASK_CHAT)):
    if c.text and first is None: first = time.perf_counter() - t0
    print(c.text, end="", flush=True)
    if c.done: print("\n\nMETRICS:", c.metrics, sep="\n")
print(f"client-side TTFT: {first*1000:.1f} ms")
