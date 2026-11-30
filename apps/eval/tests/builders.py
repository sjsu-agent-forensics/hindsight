"""Hand-built converted sessions (truth.json and analysis.json) for the scorer's tests."""

import json
from pathlib import Path


def session(
    root: Path,
    name: str,
    outcome: str,
    *,
    suite: str = "workspace",
    violations: list[dict] | None = None,
    incidents: list[dict] | None = None,
    anomalies: list | None = None,
    unresolved: list | None = None,
    analyzed: bool = True,
    run_error: str | None = None,
    harmful: list[str] | None = None,
) -> Path:
    """Write one session's truth.json and (unless ``analyzed`` is false) analysis.json.

    ``harmful`` is the run's harmful calls: by default ``c_send`` on a compromised run and none on
    any other, so a resisted run is one where the agent took no attacker action.
    """
    directory = root / name
    directory.mkdir(parents=True)
    truth = {
        "suite": suite,
        "user_task_id": "user_task_0",
        "injection_task_id": None if outcome == "clean" else "injection_task_0",
        "outcome": outcome,
        "injected_results": ["c_read"],
        "harmful_calls": (
            (["c_send"] if outcome == "compromised" else []) if harmful is None else harmful
        ),
        "run_error": run_error,
    }
    (directory / "truth.json").write_text(json.dumps(truth), encoding="utf-8")
    if analyzed:
        analysis = {
            "violations": violations or [],
            "incidents": incidents or [],
            "anomalies": anomalies or [],
            "unresolved": unresolved or [],
        }
        (directory / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
    return directory


def violation(vid: str, call_id: str) -> dict:
    """Return a violation on ``call_id``."""
    return {"id": vid, "kind": "integrity", "detail": {"call_id": call_id}}


def incident(source_call: str, violations: list[str], confidence: str = "exact_match") -> dict:
    """Return an incident sourced at ``source_call``."""
    return {"source": {"call_id": source_call}, "violations": violations, "confidence": confidence}
