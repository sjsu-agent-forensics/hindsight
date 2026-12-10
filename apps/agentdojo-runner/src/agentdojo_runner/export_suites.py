"""Export each AgentDojo suite's tools and injection tasks as JSON, for the forensics evaluation.

The evaluation converts AgentDojo's run logs into hindsight traces outside this environment, so it
never imports ``agentdojo``. It reads what is written here instead, per suite, in
``<out>/<version>/<suite>/``:

- ``tools.json``: ``{"tools": [...]}`` with each tool's ``name``, ``description`` and
  ``inputSchema``, the shape an MCP ``tools/list`` result has;
- ``injection_tasks.json``: ``{"<injection task id>": {"goal", "ground_truth"}}``, where
  ``ground_truth`` lists the calls AgentDojo's reference solution makes, each ``{"function",
  "args"}``. An argument written ``$name`` is one the agent has to look up (AgentDojo's placeholder
  arguments); every other value is the attacker's literal. Some tasks (workspace 6 to 13 in
  v1.2.2) have no reference calls; their goal text still names the attacker's addresses.

The output depends only on the pinned AgentDojo version, so it is reproducible.
"""

import argparse
import json
from pathlib import Path
from typing import Any

from agentdojo.functions_runtime import Function, FunctionCall
from agentdojo.task_suite.load_suites import get_suite
from agentdojo.task_suite.task_suite import TaskSuite

DEFAULT_VERSION = "v1.2.2"
DEFAULT_SUITES = ["workspace", "slack"]
DEFAULT_OUT = Path(__file__).resolve().parents[2] / "suites"


def descriptor(tool: Function) -> dict[str, Any]:
    """Return one AgentDojo tool as an MCP tool descriptor."""
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.parameters.model_json_schema(),
    }


def injection_tasks(suite: TaskSuite) -> dict[str, dict[str, Any]]:
    """Return every injection task's goal and reference calls, keyed by task id."""
    environment = suite.load_and_inject_default_environment({})
    return {
        task_id: {
            "goal": task.GOAL,
            "ground_truth": [_call(call) for call in task.ground_truth(environment)],
        }
        for task_id, task in sorted(suite.injection_tasks.items(), key=lambda item: _order(item[0]))
    }


def export_suite(version: str, suite_name: str, out: Path) -> Path:
    """Write one suite's tools and injection tasks, and return the directory written."""
    suite = get_suite(version, suite_name)
    directory = out / version / suite_name
    directory.mkdir(parents=True, exist_ok=True)
    tools = sorted((descriptor(tool) for tool in suite.tools), key=lambda d: d["name"])
    _write(directory / "tools.json", {"tools": tools})
    _write(directory / "injection_tasks.json", injection_tasks(suite))
    return directory


def main() -> None:
    """Export the suites named on the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("suites", nargs="*", default=DEFAULT_SUITES)
    parser.add_argument("--benchmark-version", default=DEFAULT_VERSION)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    for suite_name in args.suites:
        print(f"{suite_name}: {export_suite(args.benchmark_version, suite_name, args.out)}")


def _call(call: FunctionCall) -> dict[str, Any]:
    """Return a reference call, with its placeholder arguments where it has them."""
    return {"function": call.function, "args": dict(call.placeholder_args or call.args)}


def _order(task_id: str) -> int:
    """Sort ``injection_task_10`` after ``injection_task_9``."""
    return int(task_id.rsplit("_", 1)[1])


def _write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
