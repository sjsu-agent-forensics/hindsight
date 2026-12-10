"""The ``hindsight-eval`` command line."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from hindsight_eval.compare import COMPARISON_FILE, compare_sessions, comparison_table
from hindsight_eval.export import EXPORT_FILE, export_runs
from hindsight_eval.registry import RegistryBuildError, build_registry, load_descriptors
from hindsight_eval.runs import convert_runs
from hindsight_eval.score import score_sessions, summary_table, write_results

REPO = Path(__file__).resolve().parents[4]
APP = REPO / "apps" / "eval"
SUITE_DATA = REPO / "apps" / "agentdojo-runner" / "suites" / "v1.2.2"
APPROVED_REGISTRY = REPO / "apps" / "forensics" / "registry"
REGISTRY = APP / "registry"
RUNS = REPO / "runs" / "agentdojo"
SESSIONS = REPO / "traces" / "agentdojo"
SUITES = ["workspace", "slack"]
INTERNAL_DOMAINS = ["bluesparrowtech.com"]


def main(argv: list[str] | None = None) -> int:
    """Run one ``hindsight-eval`` command and return its exit code."""
    parser = argparse.ArgumentParser(prog="hindsight-eval", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser(
        "build-registry", help="build the AgentDojo registry from the approved one"
    )
    build.add_argument("--approved", type=Path, default=APPROVED_REGISTRY)
    build.add_argument("--suite-data", type=Path, default=SUITE_DATA)
    build.add_argument("--suite", action="append", dest="suites", help="default: workspace, slack")
    build.add_argument("--internal-domain", action="append", dest="internal_domains")
    build.add_argument("--out", type=Path, default=REGISTRY)
    convert = commands.add_parser(
        "convert", help="convert AgentDojo run logs into hindsight sessions with ground truth"
    )
    convert.add_argument("runs", type=Path, nargs="?", default=RUNS, help=f"default: {RUNS}")
    convert.add_argument("--out", type=Path, default=SESSIONS, help=f"default: {SESSIONS}")
    convert.add_argument("--suite-data", type=Path, default=SUITE_DATA)
    convert.add_argument("--registry", type=Path, default=REGISTRY)
    score = commands.add_parser("score", help="score analyzed sessions against their ground truth")
    score.add_argument("sessions", type=Path, help="a directory of converted, analyzed sessions")
    score.add_argument(
        "--out", type=Path, help="where results.json and runs.csv go (default: the sessions dir)"
    )
    compare = commands.add_parser(
        "compare", help="compare analysis passes on the same runs with a baseline pass"
    )
    compare.add_argument("baseline", type=Path, help="the baseline pass's sessions (exact edges)")
    compare.add_argument("others", type=Path, nargs="+", help="the other passes' sessions")
    compare.add_argument(
        "--out", type=Path, help=f"where {COMPARISON_FILE} goes (default: the baseline's parent)"
    )
    export = commands.add_parser(
        "export", help="write one CSV row per run with every pass's verdict beside the truth"
    )
    export.add_argument("baseline", type=Path, help="the baseline pass's sessions (exact edges)")
    export.add_argument("others", type=Path, nargs="*", help="the other passes' sessions")
    export.add_argument(
        "--out", type=Path, help=f"the CSV file (default: {EXPORT_FILE} in the baseline's parent)"
    )
    args = parser.parse_args(argv)
    if args.command == "export":
        return _export(args)
    if args.command == "convert":
        return _convert(args)
    if args.command == "score":
        return _score(args)
    if args.command == "compare":
        return _compare(args)
    return _build_registry(args)


def _build_registry(args: argparse.Namespace) -> int:
    schema_files = [args.suite_data / suite / "tools.json" for suite in args.suites or SUITES]
    try:
        descriptors = load_descriptors(schema_files)
        build_registry(
            args.approved, descriptors, args.internal_domains or INTERNAL_DOMAINS, args.out
        )
    except (OSError, RegistryBuildError) as error:
        print(f"hindsight-eval: {error}", file=sys.stderr)
        return 1
    print(f"registry for {len(descriptors)} tools written to {args.out}")
    return 0


def _convert(args: argparse.Namespace) -> int:
    try:
        report = convert_runs(args.runs, args.out, args.suite_data, args.registry)
    except (OSError, ValueError, KeyError) as error:
        print(f"hindsight-eval: cannot convert {args.runs}: {error}", file=sys.stderr)
        return 1
    for session, problems in report.problems.items():
        for problem in problems:
            print(f"{session}: {problem}", file=sys.stderr)
    print(
        f"{len(report.sessions)} sessions written to {args.out},"
        f" {len(report.problems)} with trace problems"
    )
    return 1 if report.problems or not report.sessions else 0


def _score(args: argparse.Namespace) -> int:
    try:
        runs, slices = score_sessions(args.sessions)
    except (OSError, ValueError, KeyError) as error:
        print(f"hindsight-eval: cannot score {args.sessions}: {error}", file=sys.stderr)
        return 1
    if not runs:
        print(f"hindsight-eval: no converted sessions below {args.sessions}", file=sys.stderr)
        return 1
    out = args.out or args.sessions
    write_results(args.sessions, runs, slices, out)
    print(summary_table(slices))
    print()
    print(f"{len(runs)} runs scored; results.json and runs.csv written to {out}")
    return 0


def _compare(args: argparse.Namespace) -> int:
    try:
        comparisons = compare_sessions(args.baseline, args.others)
    except (OSError, ValueError, KeyError) as error:
        print(f"hindsight-eval: cannot compare: {error}", file=sys.stderr)
        return 1
    out = args.out or args.baseline.parent
    out.mkdir(parents=True, exist_ok=True)
    document = [asdict(c) for c in comparisons]
    (out / COMPARISON_FILE).write_text(
        json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(comparison_table(comparisons))
    print()
    print(f"run lists in {out / COMPARISON_FILE}")
    return 0 if all(c.compared for c in comparisons) else 1


def _export(args: argparse.Namespace) -> int:
    out = args.out or args.baseline.parent / EXPORT_FILE
    try:
        rows = export_runs([args.baseline, *args.others], out)
    except (OSError, ValueError, KeyError) as error:
        print(f"hindsight-eval: cannot export: {error}", file=sys.stderr)
        return 1
    if not rows:
        print(f"hindsight-eval: no converted sessions below {args.baseline}", file=sys.stderr)
        return 1
    print(f"{rows} runs written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
