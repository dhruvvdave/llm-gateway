"""The offline cascade threshold replay in evals/run_eval.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "evals"))
from run_eval import cascade_steps, sweep


def row(policy, id_, correct, cost, trace=None):
    return (policy, id_), {"policy": policy, "id": id_, "ok": True, "correct": correct, "cost": cost,
                           "trace": trace or []}


def test_cascade_steps_parses_trace():
    trace = ["served:fast", "cascade:fast:confidence=0.95", "served:strong", "cascade:strong:confidence=0.90"]
    assert cascade_steps(trace) == [("fast", 0.95), ("strong", 0.90)]


def test_sweep_uses_fixed_answers_when_raising_threshold():
    cache = dict([
        # a: confident and right; b: confident but wrong; c: escalated at the recorded threshold.
        row("cascade", "a", True, 1e-6, ["cascade:fast:confidence=0.95"]),
        row("cascade", "b", False, 1e-6, ["cascade:fast:confidence=0.80"]),
        row("cascade", "c", True, 5e-6, ["cascade:fast:confidence=0.50", "cascade:strong:confidence=0.9"]),
        row("fixed", "a", True, 4e-6), row("fixed", "b", True, 4e-6), row("fixed", "c", True, 4e-6),
    ])
    out = sweep(cache, [0.7, 0.85, 1.0])
    lines = {line.split(" | ")[0].strip("| "): line for line in out.splitlines() if line.startswith(("| 0", "| 1"))}
    assert "66.7%" in lines["0.70"]  # b stays wrong
    assert "100.0%" in lines["0.85"]  # b escalates to the strong answer
    assert "67%" in lines["0.85"]  # 2 of 3 escalated


def test_compare_pairs_examples_and_counts_escalations_and_cutoffs():
    from run_eval import compare

    def r(id_, correct, cost, trace, finish="stop"):
        return ("cascade", id_), {"policy": "cascade", "id": id_, "ok": True, "correct": correct, "cost": cost,
                                  "latency_ms": 100.0, "trace": trace, "finish_reason": finish}

    esc = ["truncated:fast", "cascade:fast:confidence=0.00", "cascade:strong:confidence=0.95"]
    stop = ["cascade:fast:confidence=0.95"]
    a = dict([r("x", True, 4e-6, esc), r("y", False, 1e-6, stop), r("only-a", True, 1e-6, stop)])
    b = dict([r("x", True, 1e-6, stop), r("y", True, 1e-6, stop)])
    out = compare(a, b, ["cascade"], ("before", "after"))
    assert "2 examples in both" in out
    assert "| Accuracy | 50.0% | 100.0% | +50.0 pts |" in out
    assert "| Escalated to the next step | 50% | 0% | -50.0 pts |" in out
    assert "| First answer cut off by max_tokens | 50% | 0% | -50.0 pts |" in out
    assert "B got 1 examples right that A got wrong, and 0 wrong" in out


def test_check_settings_refuses_to_mix_budgets():
    from run_eval import check_settings

    old = {("cascade", "a"): {"id": "a", "policy": "cascade"}}  # recorded before budgets existed
    assert check_settings(old, None, 40) is None
    assert "reasoning-budget 0" in check_settings(old, 200, 40)
    new = {("cascade", "a"): {"reasoning_budget": 200, "max_tokens": 40}}
    assert check_settings(new, 200, 40) is None
    assert "--max-tokens 40" in check_settings(new, 200, 80)


def test_sweep_tokens_escalates_long_first_answers_to_the_fixed_answer():
    from run_eval import sweep_tokens

    def r(policy, id_, correct, cost, trace=None, tokens=None):
        return (policy, id_), {"policy": policy, "id": id_, "ok": True, "correct": correct, "cost": cost,
                               "trace": trace or [], "completion_tokens": tokens}

    stop = ["cascade:fast:confidence=0.95"]
    cache = dict([r("cascade", "short", True, 1e-6, stop, 25), r("cascade", "long", False, 2e-6, stop, 90)])
    fixed = dict([r("fixed", "short", True, 4e-6), r("fixed", "long", True, 4e-6)])
    out = sweep_tokens(cache, fixed, [50, 100])
    rows = {line.split(" | ")[0].strip("| "): line for line in out.splitlines() if line.startswith("| ")}
    assert "| 50.0% | 0% |" in rows["off"]
    assert "| 100.0% | 50% | $0.0035 |" in rows["50"]  # (1e-6 + 2e-6 + 4e-6) / 2 per request, x1000
    assert "| 50.0% | 0% |" in rows["100"]


def test_wilson_interval():
    from run_eval import wilson

    lo, hi = wilson(47, 50)  # the cascade's 94% on 50 examples
    assert round(lo, 3) == 0.838 and round(hi, 3) == 0.979
    assert wilson(50, 50)[1] == 1.0 and wilson(50, 50)[0] > 0.9
    assert wilson(0, 0) == (0.0, 1.0)


def test_mcnemar_exact():
    from run_eval import mcnemar_p

    assert mcnemar_p(0, 0) == 1.0
    assert mcnemar_p(5, 5) == 1.0
    assert round(mcnemar_p(6, 0), 4) == 0.0312  # 2 * (1/2)^6
    assert round(mcnemar_p(4, 0), 3) == 0.125  # four flips the same way could still be chance


def test_compare_reports_significance():
    from run_eval import compare

    def r(id_, correct):
        return ("cascade", id_), {"policy": "cascade", "id": id_, "ok": True, "correct": correct, "cost": 1e-6,
                                  "latency_ms": 100.0, "trace": [], "finish_reason": "stop"}

    a = dict(r(f"e{i}", i >= 8) for i in range(40))  # A misses the first 8
    b = dict(r(f"e{i}", True) for i in range(40))
    out = compare(a, b, ["cascade"], ("a", "b"))
    assert "Accuracy change +20.0 pts" in out and "McNemar exact p = 0.008" in out and "unlikely to be chance" in out


def test_compare_shows_fallbacks_and_unknown_cutoffs_for_older_rows():
    from run_eval import compare, report

    def r(id_, correct, trace, **extra):
        return ("cascade", id_), {"policy": "cascade", "id": id_, "ok": True, "correct": correct, "cost": 1e-6,
                                  "latency_ms": 100.0, "trace": trace, "finish_reason": "stop",
                                  "served_model": trace[-1].split(":")[1] if trace else "fast", **extra}

    escalated_old = ["served:fast", "cascade:fast:confidence=0.00", "served:strong", "cascade:strong:confidence=0.9"]
    fell_back = ["fast: groq near quota", "served:local-small", "cascade:local-small:confidence=0.95"]
    a = dict([r("x", True, escalated_old), r("y", True, ["served:fast", "cascade:fast:confidence=0.95"])])
    b = dict([r("x", True, ["served:fast", "cascade:fast:confidence=0.95"], max_tokens=40),
              r("y", False, fell_back, max_tokens=40)])
    out = compare(a, b, ["cascade"], ("before", "after"))
    assert "| First answer cut off by max_tokens | n/a (older rows) | 0% | - |" in out
    assert "| A model was skipped or failed (fallback) | 0% | 50% | +50.0 pts |" in out
    assert "fast: groq near quota (1x)" in report(b, ["cascade"])


def test_replay_escalate_swaps_in_the_fixed_answer_for_fallback_rows():
    from run_eval import replay_escalate

    def r(policy, id_, correct, served, cost=1e-6):
        return (policy, id_), {"policy": policy, "id": id_, "ok": True, "correct": correct, "cost": cost,
                               "latency_ms": 100.0, "served_model": served,
                               "trace": [f"served:{served}", f"cascade:{served}:confidence=0.95"]}

    cache = dict([r("cascade", "a", True, "fast"), r("cascade", "b", False, "local-small"),
                  r("cascade", "c", False, "local-small")])
    fixed = dict([r("fixed", "b", True, "strong", 4e-6)])  # no fixed row for c
    out = replay_escalate(cache, fixed, ["local-small"])
    assert "| local-small | 2 | 0.0% |" in out
    assert "| Accuracy | 50.0% | 100.0% | +50.0 pts |" in out  # a and b only; c can't be replayed
    assert "1 examples had no fixed row" in out
