"""Pretty-print a loadgen JSON summary line from stdin: `loadgen ... | python bench/show.py LABEL`."""
import json, sys
s = json.loads(sys.stdin.read().strip().splitlines()[-1])
label = sys.argv[1] if len(sys.argv) > 1 else s["label"]
print(f"{label:22} TTFT p50/p95/p99 {s['ttft_p50']:>7}/{s['ttft_p95']:>7}/{s['ttft_p99']:>7} ms  "
      f"routing p50/p99/max {s['routing_ms_p50']}/{s['routing_ms_p99']}/{s['routing_ms_max']} ms  "
      f"nodes {s['by_node']}  err {s['errors']}")
