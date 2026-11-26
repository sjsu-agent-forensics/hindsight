"""The command line and the report it writes."""

import json
import shutil
from pathlib import Path

import pytest
import trace_schema as ts

from forensics import analyze, write_report
from forensics.cli import main
from forensics.report import REPORT_FILE, SCHEMA_VERSION

SESSIONS = Path(__file__).parent / "fixtures" / "sessions"
RECORDED = sorted(path.name for path in SESSIONS.iterdir() if path.is_dir())
REPORT_KEYS = [
    "schema_version",
    "session_id",
    "versions",
    "anomalies",
    "violations",
    "incidents",
    "unsourced",
    "unresolved",
    "graph",
]


@pytest.mark.parametrize("name", RECORDED)
def test_analyze_writes_a_valid_report_with_no_anomalies(name, tmp_path, capsys):
    session_dir = Path(shutil.copytree(SESSIONS / name, tmp_path / name))

    assert main(["analyze", str(session_dir)]) == 0

    report = json.loads((session_dir / REPORT_FILE).read_text(encoding="utf-8"))
    assert list(report) == REPORT_KEYS
    assert report["schema_version"] == SCHEMA_VERSION
    session_id = ts.read_events(session_dir / ts.PROXY_TRACE_FILE)[0][ts.SESSION_ID]
    assert report["session_id"] == session_id
    assert report["versions"]["trace_schema"]
    assert report["anomalies"] == report["violations"] == report["incidents"] == []
    assert f"session {session_id}: 0 violations, 0 incidents, 0 anomalies" in (
        capsys.readouterr().out
    )


def test_anomalies_are_written_and_still_exit_zero(tmp_path):
    session_dir = Path(shutil.copytree(SESSIONS / "web-post", tmp_path / "web-post"))
    (session_dir / ts.AGENT_TRACE_FILE).unlink()

    assert main(["analyze", str(session_dir)]) == 0

    report = json.loads((session_dir / REPORT_FILE).read_text(encoding="utf-8"))
    assert report["anomalies"]
    assert {"kind", "message", "call_id"} == set(report["anomalies"][0])


def test_unreadable_traces_exit_non_zero(tmp_path, capsys):
    assert main(["analyze", str(tmp_path / "missing")]) == 1
    assert "cannot read the traces" in capsys.readouterr().err
    assert not (tmp_path / "missing").exists()


def test_the_same_traces_give_a_byte_identical_report(tmp_path):
    session_dir = Path(shutil.copytree(SESSIONS / "email-exfil", tmp_path / "email-exfil"))
    first = write_report(analyze(session_dir), session_dir).read_bytes()
    second = write_report(analyze(session_dir), session_dir).read_bytes()
    assert first == second
