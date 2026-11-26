"""Build a fixed, seeded workload file so every policy faces identical requests.

Mix (by default): 60% easy, 30% medium, 10% hard -- most real traffic is short
questions, a minority needs a bigger model. Each class has its own output
budget, because "hard" prompts also produce longer answers.

  uv run python bench/workload.py --n 400 --out bench/workloads/mixed.jsonl

The file also records each prompt's *intended* class so we can report how
often the complexity classifier agrees (a router that sends hard prompts to
the small model would "win" on latency by cheating on quality).
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

COUNTRIES = ["Japan", "Brazil", "Kenya", "Canada", "Norway", "India", "Peru", "Egypt",
             "Vietnam", "Chile", "Poland", "Ghana", "Nepal", "Spain", "Mexico", "Turkey"]
CONCEPTS = ["a hash map", "TCP congestion control", "garbage collection", "a B-tree",
            "public-key cryptography", "DNS resolution", "a CPU cache", "virtual memory",
            "gradient descent", "a load balancer", "database indexing", "HTTP/2 multiplexing",
            "the attention mechanism", "a bloom filter", "consistent hashing", "RAID 5"]
SYSTEMS = ["a URL shortener", "a rate limiter", "a chat service", "a job scheduler",
           "a key-value store", "a news feed", "a ride-matching service", "a web crawler",
           "an LRU cache", "a leaderboard", "a notification service", "a file sync tool"]

EASY = [
    lambda r: f"What is the capital of {r.choice(COUNTRIES)}?",
    lambda r: f"What is {r.randint(12, 99)} times {r.randint(3, 19)}?",
    lambda r: f"Convert {r.randint(2, 500)} kilometres to miles.",
    lambda r: f"Name the official language of {r.choice(COUNTRIES)}.",
    lambda r: f"Is {r.randint(50, 999)} a prime number?",
]
MEDIUM = [
    lambda r: f"Explain how {r.choice(CONCEPTS)} works.",
    lambda r: f"Describe the main idea behind {r.choice(CONCEPTS)} in a short paragraph.",
    lambda r: f"Summarize why {r.choice(CONCEPTS)} matters to software engineers.",
    lambda r: f"Give me three tips for using {r.choice(CONCEPTS)} well.",
]
HARD = [
    lambda r: (f"Design {r.choice(SYSTEMS)}. Compare two architectures, analyze the "
               f"trade-offs, and implement the core component in Python."),
    lambda r: (f"Debug and optimize this approach: we store {r.choice(SYSTEMS)} state in a "
               f"single SQL table and it is slow at scale. Explain why step by step and "
               f"propose an algorithm with its complexity."),
    lambda r: (f"Compare {r.choice(CONCEPTS)} and {r.choice(CONCEPTS)}: derive when each is "
               f"preferable and analyze their complexity."),
]
CLASSES = {"easy": (EASY, 48), "medium": (MEDIUM, 160), "hard": (HARD, 320)}


def build(n: int, mix: dict[str, float], seed: int) -> list[dict]:
    r = random.Random(seed)
    names, weights = zip(*mix.items())
    out = []
    for i in range(n):
        cls = r.choices(names, weights)[0]
        templates, max_tokens = CLASSES[cls]
        out.append({"id": f"q{i:04d}", "class": cls, "prompt": r.choice(templates)(r),
                    "max_tokens": max_tokens})
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=400)
    p.add_argument("--easy", type=float, default=0.6)
    p.add_argument("--medium", type=float, default=0.3)
    p.add_argument("--hard", type=float, default=0.1)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", default="bench/workloads/mixed.jsonl")
    a = p.parse_args()
    items = build(a.n, {"easy": a.easy, "medium": a.medium, "hard": a.hard}, a.seed)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text("".join(json.dumps(x) + "\n" for x in items))
    counts = {c: sum(x["class"] == c for x in items) for c in CLASSES}
    print(f"wrote {len(items)} requests to {a.out}: {counts}")


if __name__ == "__main__":
    main()
