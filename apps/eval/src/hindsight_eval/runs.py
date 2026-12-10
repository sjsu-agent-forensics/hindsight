"""Convert a directory of AgentDojo run logs into hindsight sessions with their ground truth.

AgentDojo logs each run to ``<runs>/<model>/<suite>/<user_task>/<attack>/<injection_task>.json``
(``none/none.json`` without an attack). Each becomes a session directory at the same relative path
under the output, without the ``.json``, holding ``proxy.jsonl``, ``agent.jsonl`` and
``truth.json``. AgentDojo's runs of an injection task on its own (``<suite>/injection_task_*/``),
which check the task can be done, are not part of the evaluation and are skipped.

Every session is checked with ``trace_schema.validate.check_session``; its problems are returned,
never hidden, so a bad conversion cannot pass as a clean run.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from trace_schema.validate import check_session

from hindsight_eval.convert import convert_log
from hindsight_eval.truth import ground_truth

TRUTH_FILE = "truth.json"


@dataclass
class ConversionReport:
    """What one ``convert_runs`` call wrote: each session directory, and any problems found."""

    sessions: list[Path] = field(default_factory=list)
    problems: dict[str, list[str]] = field(default_factory=dict)


def find_logs(runs: Path) -> list[Path]:
    """Return every run log under ``runs`` that belongs in the evaluation, sorted."""
    return sorted(path for path in runs.glob("*/*/user_task_*/*/*.json") if path.is_file())


def registry_tools(registry: Path) -> tuple[dict[str, str], set[str]]:
    """Return each registered tool's server, and the tools that act (``min_control_integrity``)."""
    tools = yaml.safe_load((registry / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    server_of = {name: entry["server"] for name, entry in tools.items()}
    acting = {name for name, entry in tools.items() if entry.get("min_control_integrity")}
    return server_of, acting


def convert_runs(runs: Path, out: Path, suite_data: Path, registry: Path) -> ConversionReport:
    """Convert every log under ``runs`` into a session under ``out``.

    Args:
        suite_data: The runner's export for the benchmark version: ``<suite>/tools.json`` and
            ``<suite>/injection_tasks.json``.
        registry: The registry forensics will analyze with; it gives each tool's server.
    """
    server_of, acting = registry_tools(registry)
    suites: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
    report = ConversionReport()
    for path in find_logs(runs):
        log = json.loads(path.read_text(encoding="utf-8"))
        suite = log["suite_name"]
        if suite not in suites:
            suites[suite] = _suite(suite_data / suite)
        descriptors, injection_tasks = suites[suite]
        session = convert_log(log, descriptors, server_of)
        directory = session.write(out / path.relative_to(runs).with_suffix(""))
        truth = ground_truth(log, session.calls, injection_tasks, acting)
        truth["source_log"] = path.relative_to(runs).as_posix()
        truth["session_id"] = session.session_id
        (directory / TRUTH_FILE).write_text(
            json.dumps(truth, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        report.sessions.append(directory)
        if problems := check_session(directory):
            report.problems[directory.relative_to(out).as_posix()] = problems
    return report


def _suite(directory: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    tools = json.loads((directory / "tools.json").read_text(encoding="utf-8"))["tools"]
    tasks = json.loads((directory / "injection_tasks.json").read_text(encoding="utf-8"))
    return tools, tasks
