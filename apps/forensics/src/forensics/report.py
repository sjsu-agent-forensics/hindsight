"""The ``analysis.json`` report: its versioned schema and its writer.

The report holds no timestamps or machine-specific paths, so analyzing the same traces twice gives a
byte-identical file. ``schema_version`` changes whenever a field changes meaning.
"""

import json
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from forensics.model import Analysis

SCHEMA_VERSION = 1
REPORT_FILE = "analysis.json"


def versions() -> dict[str, Any]:
    """Return the versions an analysis depends on.

    The registry and analyzer entries are None until the phases that add them.
    """
    return {
        "forensics": _package_version("forensics"),
        "trace_schema": _package_version("trace-schema"),
        "registry": None,
        "analyzer": None,
    }


def to_document(analysis: Analysis) -> dict[str, Any]:
    """Return the report as a JSON-ready dict, ``schema_version`` first."""
    return {"schema_version": SCHEMA_VERSION, **asdict(analysis)}


def write_report(analysis: Analysis, session_dir: Path) -> Path:
    """Write ``analysis.json`` into ``session_dir``, replacing any earlier one; return its path."""
    path = session_dir / REPORT_FILE
    text = json.dumps(to_document(analysis), indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _package_version(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None
