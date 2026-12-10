"""--analyze: the forensic analysis runs as a subprocess on the session's traces."""

import subprocess
import sys
from pathlib import Path

from launcher import main


def test_the_analysis_runs_on_the_trace_directory(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(
        subprocess, "run", lambda command: commands.append(command) or _Done(0)
    )
    main._analyze(tmp_path)
    assert commands == [
        [sys.executable, "-m", "forensics.cli", "analyze", str(tmp_path)]
    ]


def test_a_failed_analysis_is_reported_not_raised(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(subprocess, "run", lambda command: _Done(1))
    main._analyze(tmp_path)
    assert "forensic analysis failed" in capsys.readouterr().err


class _Done:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
