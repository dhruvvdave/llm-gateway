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
