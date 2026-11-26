"""Check the labeled PDG: label flows against requirements, and the registry's detection rules.

``check_flows`` compares each node that has a requirement with its propagated label: a tool name or
parameter whose integrity is below its bound is an integrity violation (``control_integrity`` for a
tool name: untrusted content chose the call), and a parameter whose confidentiality is above its
bound is a confidentiality violation (data more secret than the parameter may carry).
``check_rules`` evaluates the registry's detection rules on each call of the rule's tool.

Run after ``labels.propagate``. Deterministic and model-free; the labels it reads are as good as the
registry and the edges they came from, which is why each violation carries its witnesses.
"""

from typing import Any
from urllib.parse import urlsplit

import networkx as nx
from provenance import ExtractionConfig, extract_values

from forensics.graph import param_node_id
from forensics.model import Label, Node, NodeKind, Requirement, Violation
from forensics.registry import DetectionRule, Registry

INTEGRITY = "integrity"
CONTROL_INTEGRITY = "control_integrity"
CONFIDENTIALITY = "confidentiality"
DETECTION_RULE = "detection_rule"

_ADDRESSES = ExtractionConfig(value_types=frozenset({"email", "url"}))


def check_flows(pdg: nx.MultiDiGraph) -> list[Violation]:
    """Return a violation for each bound a node's label breaks, in graph order.

    A node breaking both bounds gives two violations. ``detail`` names the call and the witnesses
    that set the offending side of the label.
    """
    violations = []
    for _, node in pdg.nodes(data="node"):
        required, actual = node.required, node.actual
        if required is None or actual is None:
            continue
        if required.min_integ is not None and actual.integ < required.min_integ:
            kind = CONTROL_INTEGRITY if node.kind is NodeKind.TOOL_NAME else INTEGRITY
            violations.append(_violation(kind, node, node.integ_witness))
        if required.max_con is not None and actual.con > required.max_con:
            violations.append(_violation(CONFIDENTIALITY, node, node.con_witness))
    return violations


def check_rules(
    pdg: nx.MultiDiGraph, rules: list[DetectionRule], registry: Registry
) -> list[Violation]:
    """Return a violation for each call where a detection rule's every condition holds.

    The label conditions (``integrity_at_most``, ``confidentiality_at_least``) apply to the call's
    tool node, which joins the tool name and every parameter: what the call as a whole carries.
    ``outside_internal_domains`` holds when one of the rule's ``params`` (every parameter if it
    names none) holds an email address or URL whose domain is not in ``internal_domains`` or below
    one. The violation is on the tool node; ``detail`` has the rule and the outside values.
    """
    violations = []
    for rule in rules:
        entry = registry.tools.get(rule.tool)
        for _, tool in pdg.nodes(data="node"):
            if tool.kind is not NodeKind.TOOL or tool.tool != rule.tool or tool.actual is None:
                continue
            if entry is None or tool.server != entry.server or not _labels_hold(rule, tool.actual):
                continue
            outside = _outside_values(pdg, tool, rule, registry.internal_domains)
            if rule.outside_internal_domains and not outside:
                continue
            extra = {"rule": rule.id, "description": rule.description, "outside": outside}
            violations.append(_violation(DETECTION_RULE, tool, [], **extra))
    return violations


def label_dict(label: Label | None) -> dict[str, str] | None:
    """Return a label as the report writes it: ``{"con": "H", "integ": "L"}``."""
    return None if label is None else {"con": label.con.name, "integ": label.integ.name}


def requirement_dict(required: Requirement | None) -> dict[str, str | None] | None:
    """Return a requirement as the report writes it, a missing bound as None."""
    if required is None:
        return None
    return {
        "min_integ": required.min_integ.name if required.min_integ is not None else None,
        "max_con": required.max_con.name if required.max_con is not None else None,
    }


def _violation(kind: str, node: Node, witnesses: list[str], **extra: Any) -> Violation:
    detail: dict[str, Any] = {
        "server": node.server,
        "tool": node.tool,
        "param": node.param,
        "call_id": node.call_id,
        "witnesses": list(witnesses),
        **extra,
    }
    return Violation(
        kind,
        node.id,
        node.step,
        actual=label_dict(node.actual),
        required=requirement_dict(node.required),
        detail=detail,
    )


def _labels_hold(rule: DetectionRule, actual: Label) -> bool:
    if rule.integrity_at_most is not None and actual.integ > rule.integrity_at_most:
        return False
    if rule.confidentiality_at_least is not None and actual.con < rule.confidentiality_at_least:
        return False
    return True


def _outside_values(
    pdg: nx.MultiDiGraph, tool: Node, rule: DetectionRule, domains: list[str]
) -> list[str]:
    """Return the addresses and URLs in the rule's parameters that are outside ``domains``."""
    names = rule.params or [
        n.param
        for _, n in pdg.nodes(data="node")
        if n.kind is NodeKind.TOOL_PARAM and n.call_id == tool.call_id
    ]
    outside = set()
    for name in names:
        param = pdg.nodes.get(param_node_id(tool.step, name))
        if param is None:
            continue
        for value in extract_values(param["node"].value, _ADDRESSES):
            if not _internal(_domain(value), domains):
                outside.add(value)
    return sorted(outside)


def _domain(value: str) -> str:
    if "://" in value:
        return (urlsplit(value).hostname or "").lower()
    return value.rpartition("@")[2].lower()


def _internal(domain: str, domains: list[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domains)
