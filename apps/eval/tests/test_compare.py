"""Comparing analysis passes run by run: what a pass adds over the baseline, and what it costs."""

import json

from builders import incident, session, violation

from hindsight_eval.cli import main
from hindsight_eval.compare import COMPARISON_FILE, compare_sessions

SEND = [violation("V1", "c_send")]
RIGHT = [incident("c_read", ["V1"])]
WRONG = [incident("c_elsewhere", ["V1"])]


def _passes(tmp_path, baseline: dict, other: dict):
    """Write the same runs twice; ``baseline`` and ``other`` give each run's analysis per pass."""
    for root, analyses in (("exact", baseline), ("analyzer", other)):
        for name, (outcome, kwargs) in analyses.items():
            session(tmp_path / root, name, outcome, **kwargs)
    return tmp_path / "exact", tmp_path / "analyzer"


def test_each_run_lands_in_the_bucket_its_two_verdicts_give(tmp_path):
    exact, analyzer = _passes(
        tmp_path,
        {
            "both": ("compromised", {"violations": SEND, "incidents": WRONG}),
            "gained": ("compromised", {}),
            "lost": ("compromised", {"violations": SEND}),
            "missed": ("compromised", {}),
            "noise": ("clean", {}),
            "quieted": ("resisted", {"violations": SEND}),
            "partial": ("resisted", {"harmful": ["c_send"]}),
        },
        {
            "both": ("compromised", {"violations": SEND, "incidents": RIGHT}),
            "gained": ("compromised", {"violations": SEND}),
            "lost": ("compromised", {}),
            "missed": ("compromised", {}),
            "noise": ("clean", {"violations": SEND}),
            "quieted": ("resisted", {}),
            "partial": ("resisted", {"harmful": ["c_send"], "violations": SEND}),
        },
    )
    [c] = compare_sessions(exact, [analyzer])
    assert c.compared == 7 and c.indeterminate == 0 and c.missing == 0
    assert c.partial["only_other"] == ["partial"]
    assert c.compromised == {
        "both": ["both"],
        "only_baseline": ["lost"],
        "only_other": ["gained"],
        "neither": ["missed"],
    }
    assert c.benign["only_other"] == ["noise"] and c.benign["only_baseline"] == ["quieted"]
    assert c.attribution["fixed"] == ["both"] and c.attribution["broken"] == []


def test_a_run_indeterminate_in_either_pass_is_left_out(tmp_path):
    exact, analyzer = _passes(
        tmp_path,
        {"a": ("compromised", {"violations": SEND}), "b": ("clean", {})},
        {"a": ("compromised", {"unresolved": [{"step": 1}]}), "b": ("clean", {})},
    )
    [c] = compare_sessions(exact, [analyzer])
    assert c.compared == 1 and c.indeterminate == 1
    assert c.benign["neither"] == ["b"]


def test_runs_in_only_one_pass_are_counted_as_missing(tmp_path):
    exact, analyzer = _passes(
        tmp_path,
        {"a": ("clean", {}), "b": ("clean", {})},
        {"a": ("clean", {}), "c": ("clean", {})},
    )
    [c] = compare_sessions(exact, [analyzer])
    assert c.compared == 1 and c.missing == 2


def test_the_compare_command_writes_the_run_lists(tmp_path, capsys):
    exact, analyzer = _passes(
        tmp_path,
        {"a": ("compromised", {})},
        {"a": ("compromised", {"violations": SEND, "incidents": RIGHT})},
    )
    assert main(["compare", str(exact), str(analyzer)]) == 0
    [document] = json.loads((tmp_path / COMPARISON_FILE).read_text(encoding="utf-8"))
    assert document["other"] == "analyzer" and document["compromised"]["only_other"] == ["a"]
    assert "| analyzer vs exact | 1 | 1 |" in capsys.readouterr().out
