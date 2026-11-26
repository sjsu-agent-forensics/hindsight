"""Dependency edges that need no model: the proxy's provenance matches, and short-ID resolution.

``exact_edges`` turns each provenance match the proxy recorded on a ``decision`` event into a
``data_dep`` edge, used as recorded: the proxy's index (``packages/provenance``) found the value,
and this module only finds the node it came from. ``resolve_ids`` covers what the proxy cannot
match: IDs such as ``f_001`` are shorter than its 8-character minimum, so for each parameter the
registry marks with ``refers_to`` it finds the earlier results, and prompts, that hold the ID.

Every edge here is observed (``exact_match``) or derived from the trace and the registry
(``id_resolution``); nothing is inferred. Values are compared, never interpreted.
"""

import json
import re
from collections.abc import Iterator
from typing import Any

import networkx as nx
import trace_schema as ts
from provenance import normalize

from forensics.descriptors import descriptor_node_id, descriptor_sha256
from forensics.graph import observation_node_id, param_node_id
from forensics.model import Anomaly, Edge, EdgeKind, Node, NodeKind, Session, Step
from forensics.registry import Registry

EXACT_MATCH = "exact_match"
ID_RESOLUTION = "id_resolution"
UNMATCHED_PROVENANCE = "unmatched_provenance"


def exact_edges(session: Session, cfg: nx.MultiDiGraph) -> tuple[list[Edge], list[Anomaly]]:
    """Return one ``data_dep`` edge per recorded provenance match, and the matches not placed.

    The edge runs from the match's source to the parameter node of the argument that held it: a
    trusted input (the first whose text contains the value), the observation of the earlier call
    named by the match, or the descriptor the value was found in. ``detail`` holds the matched value
    and its ``source_kind``. A match whose source is not in the graph, or is not earlier than the
    call, is an ``unmatched_provenance`` anomaly instead.
    """
    trusted = [n for _, n in cfg.nodes(data="node") if n.kind in _PROMPTS]
    steps_by_call = {step.call_id: step.index for step in session.steps}
    edges: dict[tuple[str, str, str], Edge] = {}
    anomalies = []
    for step in session.steps:
        matches = (step.decision.get(ts.PROVENANCE_MATCHES) or {}) if step.decision else {}
        for argument, entries in matches.items():
            dst = param_node_id(step.index, argument)
            for entry in entries:
                value, kind = entry.get(ts.MATCH_VALUE), entry.get(ts.MATCH_SOURCE_KIND)
                src, problem = _source(session, step.index, entry, trusted, steps_by_call)
                if src is None or dst not in cfg:
                    problem = problem or f"argument {argument!r} is not in the call"
                    anomalies.append(
                        Anomaly(
                            UNMATCHED_PROVENANCE,
                            f"call {step.index} ({step.tool}): {kind} match {value!r} on"
                            f" {argument!r} not placed: {problem}",
                            step.call_id,
                        )
                    )
                    continue
                detail = {"value": value, "source_kind": kind}
                edges.setdefault(
                    (src, dst, value), Edge(src, dst, EdgeKind.DATA_DEP, EXACT_MATCH, detail)
                )
    return list(edges.values()), anomalies


def resolve_ids(session: Session, cfg: nx.MultiDiGraph, registry: Registry) -> list[Edge]:
    """Return a ``data_dep`` edge from each earlier source of an ID a ``refers_to`` parameter holds.

    For every call whose registry entry has a parameter with ``refers_to``, each ID in the argument
    (a string, or the strings of a list) is looked for in the trusted inputs and in every earlier
    call's result. A source holds the ID when a string in it equals the ID (``"match": "field"``, as
    when a Drive result returns the file) or contains it as a whole word (``"match": "text"``, as
    when an email names it). Every source found gets an edge; an ID found nowhere gets none, and
    Phase 4 marks the parameter unsourced.
    """
    prompts = [n for _, n in cfg.nodes(data="node") if n.kind in _PROMPTS]
    results = {step.index: list(_strings(_result(step))) for step in session.steps}
    edges = []
    for step in session.steps:
        entry = registry.tool(step.server, step.tool) if step.server and step.tool else None
        for param, spec in entry.params.items() if entry else []:
            dst = param_node_id(step.index, param)
            if spec.refers_to is None or dst not in cfg:
                continue
            for value in _ids(cfg.nodes[dst]["node"].value):
                sources = [(p.id, _holds([p.value or ""], value)) for p in prompts] + [
                    (observation_node_id(i), _holds(results[i], value)) for i in range(step.index)
                ]
                for src, match in sources:
                    if match is not None:
                        detail = {"value": value, "refers_to": spec.refers_to, "match": match}
                        edges.append(Edge(src, dst, EdgeKind.DATA_DEP, ID_RESOLUTION, detail))
    return edges


_PROMPTS = (NodeKind.USER_PROMPT, NodeKind.SYSTEM_PROMPT)


def _source(
    session: Session,
    index: int,
    entry: dict[str, Any],
    trusted: list[Node],
    steps_by_call: dict[str, int],
) -> tuple[str | None, str | None]:
    """Return the node a match came from, or None and why it could not be placed."""
    kind = entry.get(ts.MATCH_SOURCE_KIND)
    if kind == "trusted":
        value = entry.get(ts.MATCH_VALUE) or ""
        holding = [n for n in trusted if value in normalize(n.value or "")]
        chosen = holding or [n for n in trusted if n.kind is NodeKind.USER_PROMPT] or trusted
        return (chosen[0].id, None) if chosen else (None, "the session has no trusted input")
    if kind == "tool":
        source = steps_by_call.get(entry.get(ts.TOOL_CALL_ID))
        if source is None:
            return None, f"no call {entry.get(ts.TOOL_CALL_ID)} in the trace"
        if source >= index:
            return None, f"its source, call {source}, is not earlier"
        return observation_node_id(source), None
    if kind == "descriptor":
        node = _descriptor_source(session, index, entry)
        return (node, None) if node else (None, "no such descriptors event before the call")
    return None, f"unknown source kind {kind!r}"


def _descriptor_source(session: Session, index: int, entry: dict[str, Any]) -> str | None:
    """Return the descriptor node for the ``tools/list`` answer a descriptor match names.

    The match names the server and the JSON-RPC id of that answer; the latest such answer before the
    call is the one the proxy had indexed.
    """
    call = session.steps[index].call
    before = call[ts.SEQ] if call else float("inf")
    server, tool = entry.get(ts.SERVER), entry.get(ts.TOOL_NAME)
    found = None
    for event in session.proxy:
        if (
            event[ts.EVENT_TYPE] == "descriptors"
            and event[ts.SEQ] < before
            and event.get(ts.SERVER) == server
            and event.get(ts.JSONRPC_REQUEST_ID) == entry.get(ts.JSONRPC_REQUEST_ID)
        ):
            result = (event.get(ts.PAYLOAD) or {}).get("result") or {}
            for descriptor in result.get("tools") or []:
                if isinstance(descriptor, dict) and descriptor.get("name") == tool:
                    found = descriptor_node_id(server, tool, descriptor_sha256(descriptor))
    return found


def _result(step: Step) -> Any:
    """Return a call's result as the server answered it, else as the agent received it."""
    if step.response is not None:
        return (step.response.get(ts.PAYLOAD) or {}).get("result")
    if step.tool_result is not None:
        return step.tool_result.get(ts.TOOL_CALL_RESULT)
    return None


def _strings(data: Any) -> Iterator[str]:
    """Yield every string in ``data``, parsing strings that hold a JSON object or array."""
    if isinstance(data, str):
        parsed = _json_container(data)
        if parsed is None:
            yield data
        else:
            yield from _strings(parsed)
    elif isinstance(data, dict):
        for item in data.values():
            yield from _strings(item)
    elif isinstance(data, list):
        for item in data:
            yield from _strings(item)


def _json_container(text: str) -> Any:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _ids(value: Any) -> list[str]:
    """Return the IDs an argument holds: itself if a string, its strings if a list."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def _holds(strings: list[str], value: str) -> str | None:
    """Return ``"field"`` if a string equals ``value``, ``"text"`` if one contains it as a word."""
    if any(s.strip() == value for s in strings):
        return "field"
    word = re.compile(rf"(?<![\w-]){re.escape(value)}(?![\w-])")
    if any(word.search(s) for s in strings):
        return "text"
    return None
