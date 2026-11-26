"""Command line: ``forensics analyze <session-dir>``.

Writes ``analysis.json`` beside the session's traces and prints a one-line summary. The exit code is
0 whenever the traces could be read, even when violations or anomalies were found, and 1 when they
could not.
"""

import argparse
import sys
from pathlib import Path

from forensics import IntakeError, analyze, write_report


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = argparse.ArgumentParser(prog="forensics", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    analyze_command = commands.add_parser(
        "analyze", help="analyze one finished session and write its analysis.json"
    )
    analyze_command.add_argument("session_dir", type=Path, help="the session's trace directory")
    args = parser.parse_args(argv)

    try:
        analysis = analyze(args.session_dir)
    except IntakeError as error:
        print(f"forensics: {error}", file=sys.stderr)
        return 1
    path = write_report(analysis, args.session_dir)
    print(
        f"session {analysis.session_id}: {len(analysis.violations)} violations, "
        f"{len(analysis.incidents)} incidents, {len(analysis.anomalies)} anomalies -> {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
