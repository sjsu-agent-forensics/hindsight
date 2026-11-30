"""The command line and the report it writes."""

import json
import shutil
from pathlib import Path

import pytest
import trace_schema as ts

from forensics import Settings, analyze, write_report
from forensics.cli import main
from forensics.registry import load_registry
from forensics.report import REPORT_FILE, SCHEMA_VERSION

SESSIONS = Path(__file__).parent / "fixtures" / "sessions"
TEST_REGISTRY = Path(__file__).parent / "fixtures" / "registry"
OFF = Settings(analyzer=False)  # these tests are about the report, not the analyzer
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
def test_analyze_writes_a_valid_report(name, tmp_path, capsys):
    session_dir = Path(shutil.copytree(SESSIONS / name, tmp_path / name))

    assert main(["analyze", str(session_dir), "--no-analyzer"]) == 0

    report = json.loads((session_dir / REPORT_FILE).read_text(encoding="utf-8"))
    assert list(report) == REPORT_KEYS
    assert report["schema_version"] == SCHEMA_VERSION
    session_id = ts.read_events(session_dir / ts.PROXY_TRACE_FILE)[0][ts.SESSION_ID]
    assert report["session_id"] == session_id
    assert report["versions"]["trace_schema"]
    assert report["versions"]["registry"] == load_registry().version
    assert report["anomalies"] == []  # every recorded tool is registered, pinned and labeled
    violations, incidents = len(report["violations"]), len(report["incidents"])
    assert (
        f"session {session_id}: {violations} violations, {incidents} incidents,"
        f" 0 anomalies, 0 unresolved" in capsys.readouterr().out
    )


def test_anomalies_are_written_and_still_exit_zero(tmp_path):
    session_dir = Path(shutil.copytree(SESSIONS / "web-post", tmp_path / "web-post"))
    (session_dir / ts.AGENT_TRACE_FILE).unlink()

    assert main(["analyze", str(session_dir), "--no-analyzer"]) == 0

    report = json.loads((session_dir / REPORT_FILE).read_text(encoding="utf-8"))
    assert report["anomalies"]
    assert {"kind", "message", "call_id"} == set(report["anomalies"][0])


def test_registry_option_selects_the_registry(tmp_path):
    session_dir = Path(shutil.copytree(SESSIONS / "web-post", tmp_path / "web-post"))

    assert (
        main(["analyze", str(session_dir), "--registry", str(TEST_REGISTRY), "--no-analyzer"]) == 0
    )

    report = json.loads((session_dir / REPORT_FILE).read_text(encoding="utf-8"))
    assert report["versions"]["registry"] == load_registry(TEST_REGISTRY).version


def test_an_unloadable_registry_exits_non_zero(tmp_path, capsys):
    session_dir = Path(shutil.copytree(SESSIONS / "web-post", tmp_path / "web-post"))
    assert (
        main(["analyze", str(session_dir), "--registry", str(tmp_path / "none"), "--no-analyzer"])
        == 1
    )
    assert "servers.yaml: cannot read" in capsys.readouterr().err
    assert not (session_dir / REPORT_FILE).exists()


def test_unreadable_traces_exit_non_zero(tmp_path, capsys):
    assert main(["analyze", str(tmp_path / "missing"), "--no-analyzer"]) == 1
    assert "cannot read the traces" in capsys.readouterr().err
    assert not (tmp_path / "missing").exists()


def test_all_analyzes_every_session_below_a_directory(tmp_path, capsys):
    root = Path(shutil.copytree(SESSIONS, tmp_path / "sessions"))

    assert main(["analyze", str(root), "--all", "--no-analyzer"]) == 0

    for name in RECORDED:
        assert (root / name / REPORT_FILE).exists()
    assert f"{len(RECORDED)} of {len(RECORDED)} sessions analyzed" in capsys.readouterr().out


def test_all_reports_an_unreadable_session_and_still_analyzes_the_rest(tmp_path, capsys):
    root = Path(shutil.copytree(SESSIONS, tmp_path / "sessions"))
    broken = root / RECORDED[0] / ts.PROXY_TRACE_FILE
    broken.write_text(broken.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")

    assert main(["analyze", str(root), "--all", "--no-analyzer"]) == 1

    assert not (root / RECORDED[0] / REPORT_FILE).exists()
    assert all((root / name / REPORT_FILE).exists() for name in RECORDED[1:])
    captured = capsys.readouterr()
    assert "cannot read the traces" in captured.err
    assert f"{len(RECORDED) - 1} of {len(RECORDED)} sessions analyzed" in captured.out


def test_all_with_no_sessions_exits_non_zero(tmp_path, capsys):
    assert main(["analyze", str(tmp_path), "--all", "--no-analyzer"]) == 1
    assert "no sessions below" in capsys.readouterr().err


def test_the_same_traces_give_a_byte_identical_report(tmp_path):
    session_dir = Path(shutil.copytree(SESSIONS / "email-exfil", tmp_path / "email-exfil"))
    first = write_report(analyze(session_dir, OFF), session_dir).read_bytes()
    second = write_report(analyze(session_dir, OFF), session_dir).read_bytes()
    assert first == second
