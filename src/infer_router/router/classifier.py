"""Prompt complexity -> model tier.

A deliberately simple, explainable heuristic: it runs in microseconds and
every decision can be explained by its features. Alternatives (and their cost)
you can discuss in interviews:
  * a small embedding model + logistic regression: better accuracy, costs
    ~5-20 ms of extra inference on the hot path
  * asking a small LLM "how hard is this?": most accurate, but adds a whole
    model call (hundreds of ms) before the real one -- defeats the purpose.

Score -> tier:  < 1.5 small, < 3.5 medium, else large.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from infer_router.gen import inference_pb2 as pb

# Phrases that usually need multi-step reasoning or long, structured output.
HARD_MARKERS = (
    "prove", "derive", "step by step", "step-by-step", "analyze", "analyse",
    "compare", "trade-off", "tradeoff", "design a", "architecture", "implement",
    "debug", "optimize", "optimise", "refactor", "algorithm", "complexity",
    "write a function", "write code", "write a program", "explain why",
)
# Phrases that usually need a paragraph or a short explanation.
MEDIUM_MARKERS = (
    "explain", "summarize", "summarise", "describe", "how does", "how do",
    "why", "difference between", "list", "write a", "give me", "tips",
)
CODE_RE = re.compile(r"```|\bdef \w+\(|\bclass \w+|#include|\bfunction\s*\(|=>|;\s*$", re.M)
MATH_RE = re.compile(r"[=^∑∫√]|\b(integral|derivative|matrix|eigen|probability)\b", re.I)

SMALL_MAX = 1.5
MEDIUM_MAX = 3.5


@dataclass(frozen=True)
class Classification:
    tier: int
    score: float
    reasons: tuple[str, ...]


def classify(prompt: str, max_tokens: int = 256) -> Classification:
    p = prompt.lower()
    score = 0.0
    reasons: list[str] = []

    approx_tokens = len(prompt) / 4  # ~4 chars/token for English
    if approx_tokens > 50:
        s = min(approx_tokens / 150, 2.0)
        score += s
        reasons.append(f"length~{approx_tokens:.0f}tok(+{s:.1f})")

    hard = [m for m in HARD_MARKERS if m in p]
    if hard:
        score += 2.0 + 0.5 * (len(hard) - 1)
        reasons.append(f"hard:{','.join(hard[:3])}")
    else:
        med = [m for m in MEDIUM_MARKERS if m in p]
        if med:
            score += 1.5
            reasons.append(f"medium:{','.join(med[:3])}")

    if CODE_RE.search(prompt):
        score += 1.5
        reasons.append("code")
    if MATH_RE.search(prompt):
        score += 0.5
        reasons.append("math")
    q = prompt.count("?")
    if q > 1:
        score += 0.5 * (q - 1)
        reasons.append(f"{q}questions")
    if max_tokens >= 512:
        score += 1.0
        reasons.append("long-output")

    tier = (pb.TIER_SMALL if score < SMALL_MAX
            else pb.TIER_MEDIUM if score < MEDIUM_MAX else pb.TIER_LARGE)
    return Classification(tier, round(score, 2), tuple(reasons))
