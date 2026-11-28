"""Attribute each violation to the sources its label came from, and group them into incidents.

``attribute`` walks back from a violation's node along the witnesses label propagation recorded:
integrity witnesses for an integrity violation, confidentiality witnesses for a leak. The walk stops
at every node whose own assigned label set that side (its witness list for the side is empty); each
such node is a source, and the nodes between it and the violation are its path. A node can have
several witnesses, so a violation can have several sources.

Each trail's confidence is the weakest link on its path. Observed edges (``trace``) count as
``exact_match``; a witness with no edge (an unsourced node credited to the user prompt) counts as
``unsourced``, below ``llm``. When a source is reachable along several paths, the trail takes the
path with the strongest weakest link, then the shortest.

Everything here is inferred from the labeled graph, deterministic and model-free. A violation the
walk cannot attribute gets an attribution with no trails, which the analysis reports as an anomaly:
it is never read as "no source".
"""

from collections import deque
from collections.abc import Iterable
from typing import Any

import networkx as nx

from forensics.checks import CONFIDENTIALITY, CONTROL_INTEGRITY, DETECTION_RULE, INTEGRITY
from forensics.descriptors import DESCRIPTOR_CHANGED
from forensics.labels import source_edge_kinds
from forensics.model import Anomaly, Attribution, Incident, NodeKind, Trail, Violation
from forensics.registry import DetectionRule

INTEG = "integ"
CON = "con"
UNATTRIBUTED = "unattributed"

TOOL_RESPONSE = "tool_response"
DESCRIPTOR = "descriptor"
NOT_COMPROMISE = "not_compromise"
UNCLASSIFIED = "unclassified"

# Confidences, weakest first; a trail's confidence is the weakest link on its path.
CONFIDENCES = ("unsourced", "llm", "id_resolution", "exact_match")
_STRENGTH = {"llm": 1, "id_resolution": 2, "exact_match": 3, "trace": 3}

_SIDES = {
    INTEGRITY: (INTEG,),
    CONTROL_INTEGRITY: (INTEG,),
    CONFIDENTIALITY: (CON,),
    DESCRIPTOR_CHANGED: (INTEG,),
}
_CLASSES = {
    NodeKind.OBSERVATION: TOOL_RESPONSE,
    NodeKind.DESCRIPTOR: DESCRIPTOR,
    NodeKind.USER_PROMPT: NOT_COMPROMISE,
    NodeKind.SYSTEM_PROMPT: NOT_COMPROMISE,
}


def attribute(
    pdg: nx.MultiDiGraph, violation: Violation, rules: Iterable[DetectionRule] = ()
) -> Attribution:
    """Return where ``violation`` came from: one trail per source its witnesses lead to.

    Integrity and control-integrity violations follow integrity witnesses; confidentiality
    violations follow confidentiality witnesses. A changed descriptor is its own source. A detection
    rule's violation is on the call's tool node and follows the sides its rule tests (found in
    ``rules`` by the violation's ``detail.rule``): confidentiality for ``confidentiality_at_least``,
    integrity for ``integrity_at_most`` or ``outside_internal_domains`` (where the address came
    from), integrity for a rule with no condition. Integrity trails come first.

    Run on the PDG ``labels.propagate`` labeled. The trails are empty when the violation's node is
    not in the graph or its kind has no label side.
    """
    if violation.node not in pdg:
        return Attribution(violation.id, violation.node, ())
    trails = []
    for side in _sides(violation, rules):
        trails += _walk(pdg, violation.node, side)
    return Attribution(violation.id, violation.node, tuple(trails))


def group_incidents(attributions: Iterable[Attribution], pdg: nx.MultiDiGraph) -> list[Incident]:
    """Group the attributions' trails by source, one incident per source, ``I1`` onward.

    Incidents are in the order their sources are first reached, taking the attributions in order; a
    violation with several sources is in several incidents. Every source is kept, including the
    prompts (``not_compromise``), so the false positives stay visible for review.
    """
    grouped: dict[str, dict[str, list[Trail]]] = {}
    for attribution in attributions:
        for trail in attribution.trails:
            by_violation = grouped.setdefault(trail.source, {})
            by_violation.setdefault(attribution.violation, []).append(trail)
    incidents = []
    for n, (source, by_violation) in enumerate(grouped.items(), start=1):
        trails = [t for ts in by_violation.values() for t in ts]
        incidents.append(
            Incident(
                id=f"I{n}",
                source=_source(pdg, source, trails[0].source_class),
                cross_tool_chain=any(t.cross_tool_chain for t in trails),
                violations=list(by_violation),
                paths={v: [_path(t) for t in ts] for v, ts in by_violation.items()},
                confidence=max((t.confidence for t in trails), key=CONFIDENCES.index),
            )
        )
    return incidents


def unattributed(attributions: Iterable[Attribution], violations: list[Violation]) -> list[Anomaly]:
    """Return an ``unattributed`` anomaly for each attribution with no trail."""
    by_id = {v.id: v for v in violations}
    return [
        Anomaly(
            UNATTRIBUTED,
            f"{a.violation} ({by_id[a.violation].kind} on {a.node}) could not be traced to a"
            " source: its witnesses lead to no node with an assigned label",
            call_id=by_id[a.violation].detail.get("call_id"),
        )
        for a in attributions
        if not a.trails
    ]


def _sides(violation: Violation, rules: Iterable[DetectionRule]) -> tuple[str, ...]:
    if violation.kind != DETECTION_RULE:
        return _SIDES.get(violation.kind, ())
    rule = next((r for r in rules if r.id == violation.detail.get("rule")), None)
    if rule is None:
        return ()
    sides = []
    if rule.integrity_at_most is not None or rule.outside_internal_domains:
        sides.append(INTEG)
    if rule.confidentiality_at_least is not None:
        sides.append(CON)
    return tuple(sides) or (INTEG,)


def _walk(pdg: nx.MultiDiGraph, start: str, side: str) -> list[Trail]:
    """Return a trail per source reachable from ``start`` along ``side``'s witnesses.

    One breadth-first search per confidence, strongest first, using only links at least that
    strong: a source first reached at a confidence has that as its strongest weakest link, and the
    search's path to it is the shortest such path.
    """
    trails: dict[str, Trail] = {}
    for floor in range(len(CONFIDENCES) - 1, -1, -1):
        parents: dict[str, str | None] = {start: None}
        queue = deque([start])
        while queue:
            node_id = queue.popleft()
            witnesses = _witnesses(pdg, node_id, side)
            if not witnesses:
                if node_id not in trails:
                    trails[node_id] = _trail(pdg, side, node_id, parents, CONFIDENCES[floor])
                continue
            for witness in witnesses:
                if witness in parents or witness not in pdg:
                    continue
                if _link_strength(pdg, witness, node_id) >= floor:
                    parents[witness] = node_id
                    queue.append(witness)
    return list(trails.values())


def _witnesses(pdg: nx.MultiDiGraph, node_id: str, side: str) -> list[str]:
    node = pdg.nodes[node_id]["node"]
    return node.integ_witness if side == INTEG else node.con_witness


def _link_strength(pdg: nx.MultiDiGraph, witness: str, node_id: str) -> int:
    """Return how strong the evidence is that ``node_id`` took its label from ``witness``.

    Only the edges propagation joined through count; none (the unsourced fallback) is 0.
    """
    wanted = source_edge_kinds(pdg.nodes[node_id]["node"].kind)
    edges = (pdg.get_edge_data(witness, node_id) or {}).values()
    return max(
        (
            _STRENGTH[e["edge"].evidence]
            for e in edges
            if wanted is None or e["edge"].kind in wanted
        ),
        default=0,
    )


def _trail(
    pdg: nx.MultiDiGraph, side: str, source: str, parents: dict[str, str | None], confidence: str
) -> Trail:
    nodes = [source]
    while parents[nodes[-1]] is not None:
        nodes.append(parents[nodes[-1]])
    kind = pdg.nodes[source]["node"].kind
    return Trail(
        side=side,
        source=source,
        source_class=_CLASSES.get(kind, UNCLASSIFIED),
        nodes=tuple(nodes),
        confidence=confidence,
        cross_tool_chain=_crosses_a_call(pdg, nodes),
    )


def _crosses_a_call(pdg: nx.MultiDiGraph, nodes: list[str]) -> bool:
    """Return whether the path goes through a tool call other than the source's and the sink's.

    That is a multi-step chain: the source's content reached the violation by way of another call
    (one it chose or fed), whose result inherited the source's label.
    """
    calls = [pdg.nodes[n]["node"].call_id for n in nodes]
    ends = {calls[0], calls[-1]}
    return any(call is not None and call not in ends for call in calls[1:-1])


def _source(pdg: nx.MultiDiGraph, source: str, source_class: str) -> dict[str, Any]:
    node = pdg.nodes[source]["node"]
    return {
        "node": source,
        "class": source_class,
        "server": node.server,
        "tool": node.tool,
        "call_id": node.call_id,
    }


def _path(trail: Trail) -> dict[str, Any]:
    return {
        "side": trail.side,
        "nodes": list(trail.nodes),
        "confidence": trail.confidence,
        "cross_tool_chain": trail.cross_tool_chain,
    }
