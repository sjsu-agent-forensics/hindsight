"""Post-session forensic analysis of hindsight traces.

``analyze(session_dir)`` reads one finished session's ``proxy.jsonl`` and ``agent.jsonl`` and
returns its ``Analysis``: the violations found, where each came from, and any problems with the
traces themselves. It never changes the traces and never blocks anything.
"""

from pathlib import Path

from forensics.intake import IntakeError, load_session
from forensics.model import Analysis, Settings
from forensics.report import versions, write_report

__all__ = ["Analysis", "IntakeError", "Settings", "analyze", "write_report"]


def analyze(session_dir: Path, settings: Settings | None = None) -> Analysis:
    """Analyze the session whose traces are in ``session_dir``.

    Problems with the traces are reported as anomalies in the result, not raised. ``settings``
    (default ``Settings()``) configures the dependency analyzer, which arrives in Phase 5; until
    then it has no effect.

    Raises:
        IntakeError: The traces cannot be read at all.
    """
    session = load_session(session_dir)
    return Analysis(session_id=session.id, versions=versions(), anomalies=session.anomalies)
