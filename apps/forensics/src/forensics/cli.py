"""Command line: ``forensics analyze <session-dir>``.

Writes ``analysis.json`` beside the session's traces and prints a one-line summary. The exit code is
0 whenever the analysis ran, even when violations or anomalies were found, and 1 when the traces,
the registry or the settings could not be read. Settings come from ``forensics.toml``
(``--config``).
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from forensics import ConfigError, IntakeError, RegistryError, analyze, load_settings, write_report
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
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.config)
        settings = replace(settings, registry_dir=args.registry or settings.registry_dir)
        if args.no_analyzer:
            settings = replace(settings, analyzer=False)
        analysis = analyze(args.session_dir, settings)
    except (ConfigError, IntakeError, RegistryError) as error:
        print(f"forensics: {error}", file=sys.stderr)
        return 1
    path = write_report(analysis, args.session_dir)
    if args.dot is not None:
        args.dot.write_text(to_dot(analysis.graph), encoding="utf-8")
    print(
        f"session {analysis.session_id}: {len(analysis.violations)} violations, "
        f"{len(analysis.incidents)} incidents, {len(analysis.anomalies)} anomalies, "
        f"{len(analysis.unresolved)} unresolved -> {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
