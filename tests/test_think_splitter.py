"""ThinkSplitter: reasoning vs answer, with tags split across stream chunks."""
from infer_router.worker.llama_backend import ThinkSplitter


def run(chunks):
    sp = ThinkSplitter()
    parts = [p for c in chunks for p in sp.feed(c)] + sp.flush()
    r = "".join(p.get("reasoning", "") for p in parts)
    a = "".join(p.get("text", "") for p in parts)
    first_answer = next((i for i, p in enumerate(parts) if "text" in p), None)
    return r, a, first_answer


def test_whole_tags():
    assert run(["<think>\nhmm</think>\n\nAnswer: 6:15"])[:2] == ("\nhmm", "Answer: 6:15")


def test_tags_split_across_chunks():
    r, a, _ = run(["<thi", "nk>abc</th", "ink>", "ans", "wer"])
    assert (r, a) == ("abc", "answer")


def test_no_opening_tag():
    assert run(["step 1 ", "step 2</think>done"])[:2] == ("step 1 step 2", "done")


def test_budget_ran_out_mid_thought():
    r, a, first = run(["<think>still ", "going"])
    assert (r, a, first) == ("still going", "", None)


def test_answer_text_after_close_passes_through():
    r, a, _ = run(["<think>x</think>", "a", "<think> is literal here"])
    assert a == "a<think> is literal here"
