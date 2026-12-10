"""Post-session forensic analysis of hindsight traces.

``analyze(session_dir)`` reads one finished session's ``proxy.jsonl`` and ``agent.jsonl`` and
returns its ``Analysis``: the violations found, the incidents that group them by the source each
came from, and any problems with the traces themselves. It never changes the traces and never blocks
anything.
"""

from dataclasses import replace
from pathlib import Path
from typing import Any

import networkx as nx

from forensics.analyzer import UNRESOLVED, model_id, prompt_version, run_analyzer
from forensics.attribute import attribute, group_incidents, unattributed
from forensics.checks import check_flows, check_rules
from forensics.config import ConfigError, load_settings
from forensics.deps_exact import exact_edges, resolve_ids
from forensics.descriptors import check_descriptors
from forensics.graph import build_cfg, build_pdg, to_node_link
from forensics.intake import IntakeError, load_session
from forensics.labels import assign, propagate
from forensics.model import Analysis, Edge, Session, Settings, Violation
from forensics.registry import Registry, RegistryError, load_registry
from forensics.report import versions, write_report

__all__ = [
    "Analysis",
    "ConfigError",
    "IntakeError",
    "Registry",
    "RegistryError",
    "Settings",
    "analyze",
    "load_registry",
    "load_settings",
    "write_report",
]


def analyze(session_dir: Path, settings: Settings | None = None) -> Analysis:
    """Analyze the session whose traces are in ``session_dir``.

    Problems with the traces are reported as anomalies in the result, not raised. ``settings``
    (default ``Settings()``) names the registry and configures the dependency analyzer. With the
    analyzer on, the graph gains its inferred edges before labeling, so the labels and checks run
    on the enriched graph; a tool call it could not decide is listed in ``unresolved``. Each
    violation is then attributed to its sources, and the violations are grouped into incidents by
    source; one with no source found is an ``unattributed`` anomaly.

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
    fixed = exact + resolve_ids(session, cfg, registry)
    inferred, unresolved, analyzer = [], [], None
    if settings.analyzer:
        model = model_id(settings)
        inferred, unresolved = _analyze_dependencies(session, cfg, fixed, registry, settings, model)
        analyzer = {"model": model, "prompt": prompt_version()}
    pdg = build_pdg(cfg, fixed + inferred, registry)
    label_anomalies = assign(pdg, registry)
    unsourced = propagate(pdg)
    violations += check_flows(pdg) + check_rules(pdg, registry.detection_rules, registry)
    violations = _numbered(violations)
    attributions = [attribute(pdg, v, registry.detection_rules) for v in violations]
    anomalies = session.anomalies + descriptor_anomalies + provenance_anomalies + label_anomalies
    return Analysis(
        session_id=session.id,
        versions=versions(registry, analyzer),
        anomalies=anomalies + unattributed(attributions, violations),
        violations=violations,
        incidents=group_incidents(attributions, pdg),
        unsourced=unsourced,
        unresolved=unresolved,
        graph=to_node_link(pdg),
    )


def _analyze_dependencies(
    session: Session,
    cfg: nx.MultiDiGraph,
    fixed: list[Edge],
    registry: Registry,
    settings: Settings,
    model: str,
) -> tuple[list[Edge], list[dict[str, Any]]]:
    """Run the analyzer over every call; return its edges and the calls it left unresolved.

    A fixed edge the analyzer left out stays in the graph, marked ``analyzer_omitted``.
    """
    base = build_pdg(cfg, fixed, registry)
    edges, results, omitted = run_analyzer(session, base, settings, model=model)
    missing = set(omitted)
    for edge in fixed:
        if (edge.src, edge.dst) in missing:
            edge.detail["analyzer_omitted"] = True
    unresolved = [
        {"call_id": r.call_id, "step": r.step, "reason": r.reason}
        for r in results
        if r.status == UNRESOLVED
    ]
    return edges, unresolved


def _numbered(violations: list[Violation]) -> list[Violation]:
    """Give each violation its report id, ``V1`` onward, in the order the checks found them."""
    return [replace(violation, id=f"V{n}") for n, violation in enumerate(violations, start=1)]
