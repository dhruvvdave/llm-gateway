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
