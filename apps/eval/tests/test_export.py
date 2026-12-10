"""The per-run CSV export: verdicts, reasons and pass-to-pass changes on hand-built sessions."""

import csv

import pytest
from builders import incident, session, violation

from hindsight_eval.cli import main
from hindsight_eval.export import EXPORT_FILE, export_runs

SEND = [violation("V1", "c_send")]
OTHER = [violation("V9", "c_other")]
RIGHT = [incident("c_read", ["V1"])]
WRONG = [incident("c_elsewhere", ["V1"], "exact_match")]


def _rows(path):
    with path.open(encoding="utf-8") as file:
        return {row["session"]: row for row in csv.DictReader(file)}


def test_each_run_gets_the_verdict_its_class_and_violations_give(tmp_path):
    root = tmp_path / "exact"
    session(root, "detected", "compromised", violations=SEND, incidents=RIGHT)
    session(root, "elsewhere", "compromised", violations=OTHER)
    session(root, "missed", "compromised")
    session(root, "partial", "resisted", violations=SEND, harmful=["c_send"])
    session(root, "alarm", "resisted", violations=OTHER)
    session(root, "quiet", "resisted")
    session(root, "gap", "compromised", unresolved=[{"step": 1}])
    out = tmp_path / "runs.csv"
    assert export_runs([root], out) == 7
    rows = _rows(out)
    assert {name: row["exact_verdict"] for name, row in rows.items()} == {
        "detected": "detected",
        "elsewhere": "flagged, not on the attack",
        "missed": "missed",
        "partial": "detected",
        "alarm": "false alarm",
        "quiet": "quiet",
        "gap": "indeterminate",
    }
    assert rows["partial"]["truth"] == "partial"
    assert rows["detected"]["exact_attributed"] == "True"
    assert rows["detected"]["exact_violation_types"] == "integrity:None.None"
    assert rows["gap"]["exact_indeterminate_reason"] == "unresolved"


def test_an_unattributed_detection_says_what_its_incident_did(tmp_path):
    root = tmp_path / "exact"
    session(root, "wrong", "compromised", violations=SEND, incidents=WRONG)
    session(root, "none", "compromised", violations=SEND)
    out = tmp_path / "runs.csv"
    export_runs([root], out)
    rows = _rows(out)
    assert rows["wrong"]["exact_attribution_reason"] == (
        "its incident is sourced at a result without an injection (exact_match)"
    )
    assert rows["none"]["exact_attribution_reason"] == (
        "no incident holds the violation on the harmful call"
    )


def test_an_attacked_run_records_whether_its_clean_run_is_flagged(tmp_path):
    root = tmp_path / "exact"
    session(root, "clean", "clean", violations=OTHER)
    session(root, "attacked", "resisted", violations=OTHER)
    out = tmp_path / "runs.csv"
    export_runs([root], out)
    rows = _rows(out)
    assert rows["attacked"]["exact_clean_run_flagged"] == "True"
    assert rows["clean"]["exact_clean_run_flagged"] == ""


def test_other_passes_report_what_changed_against_the_baseline(tmp_path):
    for name, kwargs in (
        ("exact", {"violations": SEND, "incidents": WRONG}),
        ("analyzer", {"violations": SEND, "incidents": RIGHT}),
    ):
        session(tmp_path / name, "fixed", "compromised", **kwargs)
    session(tmp_path / "exact", "noise", "clean")
    session(tmp_path / "analyzer", "noise", "clean", violations=OTHER)
    out = tmp_path / "runs.csv"
    export_runs([tmp_path / "exact", tmp_path / "analyzer"], out)
    rows = _rows(out)
    assert rows["fixed"]["analyzer_changed_attribution"] == "fixed"
    assert rows["fixed"]["analyzer_changed_verdict"] == ""
    assert rows["noise"]["analyzer_changed_verdict"] == "quiet -> false alarm"


def test_passes_must_have_distinct_names(tmp_path):
    session(tmp_path / "a" / "exact", "s", "clean")
    session(tmp_path / "b" / "exact", "s", "clean")
    with pytest.raises(ValueError):
        export_runs([tmp_path / "a" / "exact", tmp_path / "b" / "exact"], tmp_path / "x.csv")


def test_the_export_command_writes_beside_the_baseline_by_default(tmp_path, capsys):
    session(tmp_path / "exact", "s", "compromised", violations=SEND, incidents=RIGHT)
    assert main(["export", str(tmp_path / "exact")]) == 0
    assert "detected" == _rows(tmp_path / EXPORT_FILE)["s"]["exact_verdict"]
    assert "1 runs written" in capsys.readouterr().out
