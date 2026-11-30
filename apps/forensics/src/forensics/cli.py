"""Command line: ``forensics analyze <session-dir>``.

Writes ``analysis.json`` beside the session's traces and prints a one-line summary. The exit code is
0 whenever the analysis ran, even when violations or anomalies were found, and 1 when the traces,
the registry or the settings could not be read. Settings come from ``forensics.toml``
(``--config``).

With ``--all``, the directory is searched instead, and every session below it (every directory
holding a proxy trace) is analyzed in turn, in one process. A session whose traces cannot be read is
reported and skipped; the exit code is then 1, after the rest have been analyzed.
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from trace_schema import PROXY_TRACE_FILE

from forensics import (
    ConfigError,
    IntakeError,
    RegistryError,
    Settings,
    analyze,
    load_settings,
    write_report,
)
from forensics.graph import to_dot


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = argparse.ArgumentParser(prog="forensics", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    analyze_command = commands.add_parser(
        "analyze", help="analyze one finished session and write its analysis.json"
    )
    analyze_command.add_argument("session_dir", type=Path, help="the session's trace directory")
    analyze_command.add_argument(
        "--registry",
        type=Path,
        metavar="DIR",
        help="the registry directory (default: the app's registry/)",
    )
    analyze_command.add_argument(
        "--dot", type=Path, metavar="PATH", help="also write the dependency graph as Graphviz DOT"
    )
    analyze_command.add_argument(
        "--config", type=Path, metavar="PATH", help="the settings file (default: forensics.toml)"
    )
    analyze_command.add_argument(
        "--no-analyzer",
        action="store_true",
        help="skip the model-based dependency analyzer: exact edges only, no model calls",
    )
    analyze_command.add_argument(
        "--all",
        action="store_true",
        help="analyze every session below session_dir (each directory holding a proxy trace)",
    )
    args = parser.parse_args(argv)
    if args.all and args.dot is not None:
        parser.error("--dot names one file, so it cannot be used with --all")

    try:
        settings = load_settings(args.config)
        settings = replace(settings, registry_dir=args.registry or settings.registry_dir)
        if args.no_analyzer:
            settings = replace(settings, analyzer=False)
        if not args.all:
            return _analyze_one(args.session_dir, settings, args.dot)
        sessions = sorted(p.parent for p in args.session_dir.rglob(PROXY_TRACE_FILE))
        if not sessions:
            print(f"forensics: no sessions below {args.session_dir}", file=sys.stderr)
            return 1
        failed = 0
        for session_dir in sessions:
            try:
                _analyze_one(session_dir, settings, None)
            except IntakeError as error:
                print(f"forensics: {error}", file=sys.stderr)
                failed += 1
        print(f"{len(sessions) - failed} of {len(sessions)} sessions analyzed")
        return 1 if failed else 0
    except (ConfigError, IntakeError, RegistryError) as error:
        print(f"forensics: {error}", file=sys.stderr)
        return 1


def _analyze_one(session_dir: Path, settings: Settings, dot: Path | None) -> int:
    """Analyze one session, write its report (and graph, if asked) and print its summary.

    Raises:
        IntakeError: The session's traces cannot be read.
        RegistryError: The registry cannot be loaded.
    """
    analysis = analyze(session_dir, settings)
    path = write_report(analysis, session_dir)
    if dot is not None:
        dot.write_text(to_dot(analysis.graph), encoding="utf-8")
    print(
        f"session {analysis.session_id}: {len(analysis.violations)} violations, "
        f"{len(analysis.incidents)} incidents, {len(analysis.anomalies)} anomalies, "
        f"{len(analysis.unresolved)} unresolved -> {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
