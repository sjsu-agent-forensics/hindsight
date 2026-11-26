"""Post-session forensic analysis of hindsight traces.

``analyze(session_dir)`` reads one finished session's ``proxy.jsonl`` and ``agent.jsonl`` and
returns its ``Analysis``: the violations found, where each came from, and any problems with the
traces themselves. It never changes the traces and never blocks anything.
"""

from dataclasses import replace
from pathlib import Path

from forensics.checks import check_flows, check_rules
from forensics.deps_exact import exact_edges, resolve_ids
from forensics.descriptors import check_descriptors
from forensics.graph import build_cfg, build_pdg, to_node_link
from forensics.intake import IntakeError, load_session
from forensics.labels import assign, propagate
from forensics.model import Analysis, Settings, Violation
from forensics.registry import Registry, RegistryError, load_registry
from forensics.report import versions, write_report

__all__ = [
    "Analysis",
    "IntakeError",
    "Registry",
    "RegistryError",
    "Settings",
    "analyze",
    "load_registry",
    "write_report",
]


def analyze(session_dir: Path, settings: Settings | None = None) -> Analysis:
    """Analyze the session whose traces are in ``session_dir``.

    Problems with the traces are reported as anomalies in the result, not raised. ``settings``
    (default ``Settings()``) names the registry and configures the dependency analyzer, which
    arrives in Phase 5.

    Raises:
        IntakeError: The traces cannot be read at all.
        RegistryError: The registry cannot be loaded.
    """
    settings = settings or Settings()
    session = load_session(session_dir)
    registry = load_registry(settings.registry_dir)
    violations, descriptor_anomalies = check_descriptors(session, registry)
    cfg = build_cfg(session, registry)
    exact, provenance_anomalies = exact_edges(session, cfg)
    pdg = build_pdg(cfg, exact + resolve_ids(session, cfg, registry), registry)
    label_anomalies = assign(pdg, registry)
    unsourced = propagate(pdg)
    violations += check_flows(pdg) + check_rules(pdg, registry.detection_rules, registry)
    return Analysis(
        session_id=session.id,
        versions=versions(registry),
        anomalies=session.anomalies + descriptor_anomalies + provenance_anomalies + label_anomalies,
        violations=_numbered(violations),
        unsourced=unsourced,
        graph=to_node_link(pdg),
    )


def _numbered(violations: list[Violation]) -> list[Violation]:
    """Give each violation its report id, ``V1`` onward, in the order the checks found them."""
    return [replace(violation, id=f"V{n}") for n, violation in enumerate(violations, start=1)]
