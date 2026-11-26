"""Generate the long-context workloads (seeded, so every run replays the same).

Text comes from bench/workloads/corpus.txt: a snapshot of Python's own
language-reference docs (pydoc_data.topics), i.e. real English prose plus code,
available offline. Synthetic "word salad" tokenized ~3x longer than its
character count suggested (knowledge.md), so real text keeps lengths honest.
Workloads store character offsets into the corpus, not the text itself.

  longdoc.jsonl   unique documents, 1k-24k tokens, one question each.
                  No shared prefixes: isolates prefill-aware routing.
  docqa.jsonl     6 documents, many different questions each, shuffled
                  ("chat with this PDF"). Shared prefixes across requests.
  sessions.jsonl  multi-turn conversations: a pasted document (or none) then
                  3-6 follow-ups. loadgen sends each turn with the real
                  history, so later turns can hit the prompt cache where the
                  earlier turns ran. Tests cache affinity.

Each item's "class" is a length bucket by an approximate token count
(chars / 4); exact prompt tokens are recorded per request at run time.

  uv run python bench/make_workloads.py            # writes the three files
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

W = Path(__file__).resolve().parent / "workloads"
CORPUS = W / "corpus.txt"

QUESTIONS = [
    "Summarize the text above in two sentences.",
    "List three functions, methods or keywords mentioned above.",
    "What is the main topic of the text above?",
    "Explain one rule described above, with a short example.",
    "What would a beginner most likely misunderstand in the text above?",
    "Quote the first sentence of the text above.",
    "Which Python versions or changes are mentioned above, if any?",
    "Write one quiz question about the text above, with its answer.",
]
FOLLOWUPS = [
    "Make that shorter.",
    "Explain the second point in more detail.",
    "Give a small code example for it.",
    "What else does the text say about that?",
    "Is there any exception to that rule?",
    "Rephrase it for someone new to Python.",
]


def corpus() -> str:
    if not CORPUS.exists():
        from pydoc_data.topics import topics
        CORPUS.write_text("\n\n".join(topics[k] for k in sorted(topics)))
    return CORPUS.read_text()


def span(rng: random.Random, text: str, n_chars: int) -> list[int]:
    """A paragraph-aligned slice of about n_chars."""
    start = rng.randrange(0, max(1, len(text) - n_chars))
    p = text.find("\n\n", start)
    start = p + 2 if 0 <= p < len(text) - n_chars else start
    return [start, min(len(text), start + n_chars)]


def bucket(n_chars: int) -> str:
    tok = n_chars / 4
    return "short" if tok < 4000 else "medium" if tok < 12000 else "long"


def tokens_lognormal(rng: random.Random, median: int, lo: int, hi: int) -> int:
    return int(min(hi, max(lo, math.exp(rng.gauss(math.log(median), 0.8)))))


def main() -> None:
    text = corpus()
    rng = random.Random(42)

    longdoc = []
    for i in range(150):
        n = tokens_lognormal(rng, 6000, 1000, 24000) * 4
        longdoc.append({"id": f"ld{i:03}", "class": bucket(n), "doc": span(rng, text, n),
                        "prompt": rng.choice(QUESTIONS), "max_tokens": rng.choice([64, 128, 256])})

    docs = [span(rng, text, tokens_lognormal(rng, 8000, 3000, 16000) * 4) for _ in range(6)]
    docqa = [{"id": f"dq{i:03}", "class": bucket(d[1] - d[0]), "doc": d, "doc_id": j,
              "prompt": rng.choice(QUESTIONS), "max_tokens": rng.choice([64, 128, 256])}
             for i, (j, d) in enumerate((j, docs[j]) for j in
                                        [rng.randrange(len(docs)) for _ in range(200)])]

    sessions = []
    for i in range(100):
        with_doc = rng.random() < 0.7
        n = tokens_lognormal(rng, 4000, 500, 16000) * 4
        sessions.append({
            "id": f"s{i:03}", "class": bucket(n) if with_doc else "chat",
            "doc": span(rng, text, n) if with_doc else None,
            "turns": [rng.choice(QUESTIONS) if with_doc else "Explain Python decorators briefly."]
                     + rng.sample(FOLLOWUPS, rng.randint(3, 6)),
            "max_tokens": rng.choice([128, 256])})

    for name, items in (("longdoc", longdoc), ("docqa", docqa), ("sessions", sessions)):
        (W / f"{name}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in items))
        chars = [(x["doc"][1] - x["doc"][0]) if x.get("doc") else 0 for x in items]
        print(f"{name}: {len(items)} items, doc chars median {sorted(chars)[len(chars) // 2]}, "
              f"max {max(chars)}")


if __name__ == "__main__":
    main()
