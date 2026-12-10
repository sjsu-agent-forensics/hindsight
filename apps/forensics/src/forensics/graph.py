"""The session's control flow graph (CFG) and program dependency graph (PDG), as AgentArmor builds
them, plus descriptor nodes.

The CFG has a node for each trusted input, each model step, each tool descriptor, and per tool call
a tool name node, one parameter node per argument, a tool node and an observation node, joined by
``control_flow`` edges in trace order. The PDG drops the model steps and the control flow, links
each call's name and parameters into its tool and the tool into its observation (``data_flow``),
adds a data node for each version of each data entity a call reads or writes, and merges in the
dependency edges. Everything here is observed from the traces or read from the registry; nothing is
inferred, and no model is called.

Graphs are ``networkx.MultiDiGraph`` objects keyed by node id; each node's ``node`` attribute is its
``Node`` and each edge's ``edge`` attribute its ``Edge``.
"""

from dataclasses import asdict
from enum import Enum
from typing import Any

import networkx as nx
import trace_schema as ts

from forensics.descriptors import recorded_descriptors
from forensics.model import Edge, EdgeKind, Event, Level, Node, NodeKind, Session, Step
from forensics.registry import Registry

TRACE = "trace"


class GraphCycleError(Exception):
    """The PDG has a cycle, which no session can produce: a dependency edge points backwards."""


def prompt_node_id(kind: str, n: int) -> str:
    """Return the id of the ``n``-th trusted input of ``kind`` (``user_prompt``, ...), from 0."""
    return f"{kind}:{n}"


def llm_node_id(k: int) -> str:
    """Return the id of the agent's ``k``-th model step, from 0."""
    return f"llm:{k}"


def name_node_id(index: int) -> str:
    """Return the id of tool call ``index``'s tool name node."""
    return f"call:{index}:name"


def param_node_id(index: int, param: str) -> str:
    """Return the id of tool call ``index``'s parameter node for argument ``param``."""
    return f"call:{index}:param:{param}"


def tool_node_id(index: int) -> str:
    """Return the id of tool call ``index``'s tool node."""
    return f"call:{index}:tool"


def observation_node_id(index: int) -> str:
    """Return the id of tool call ``index``'s observation node (its result)."""
    return f"call:{index}:observation"


def data_node_id(entity: str, version: int | None) -> str:
    """Return the id of a data entity's version: None before any write, else the writing call."""
    return f"data:{entity}@{'initial' if version is None else version}"


def call_arguments(step: Step) -> dict[str, Any]:
    """Return the call's arguments as they reached the server, else as the agent sent them."""
    if step.call is not None:
        params = step.call.get(ts.PAYLOAD, {}).get("params", {})
        return params.get("arguments") or {}
    if step.tool_call is not None:
        return step.tool_call.get(ts.TOOL_CALL_ARGUMENTS) or {}
    return {}


def call_result(step: Step) -> Any:
    """Return the call's result as the server answered it, else as the agent received it."""
    if step.response is not None:
        return (step.response.get(ts.PAYLOAD) or {}).get("result")
    if step.tool_result is not None:
        return step.tool_result.get(ts.TOOL_CALL_RESULT)
    return None


def build_cfg(session: Session, registry: Registry) -> nx.MultiDiGraph:
    """Build the session's control flow graph.

    Calls run in the order they reached the proxy; a model step comes just before the first call it
    requested, and model steps that requested none come where the agent recorded them. Descriptor
    nodes have no control flow; each records the registry's pin for its tool and whether the
    recorded hash matches it.
    """
    cfg = nx.MultiDiGraph()
    chain = _trusted_nodes(session)
    for node in chain + _descriptor_nodes(session, registry):  # prompts first, then descriptors
        cfg.add_node(node.id, node=node)

    llm_steps = [e for e in session.agent if e[ts.EVENT_TYPE] == "llm_step"]
    llm_index = {id(event): k for k, event in enumerate(llm_steps)}
    emitted = 0
    for step in session.steps:
        if step.llm_step is not None:
            while emitted <= llm_index[id(step.llm_step)]:
                chain.append(_llm_node(llm_steps, emitted, session.steps))
                emitted += 1
        chain.extend(_call_nodes(step))
    while emitted < len(llm_steps):
        chain.append(_llm_node(llm_steps, emitted, session.steps))
        emitted += 1

    for node in chain:
        cfg.add_node(node.id, node=node)
    for src, dst in zip(chain, chain[1:]):
        _add_edge(cfg, Edge(src.id, dst.id, EdgeKind.CONTROL_FLOW, TRACE))
    return cfg


def build_pdg(cfg: nx.MultiDiGraph, edges: list[Edge], registry: Registry) -> nx.MultiDiGraph:
    """Build the program dependency graph from the CFG and the dependency edges.

    Data nodes come from each call's registry ``side_effects``: a read links the entity's current
    version into the tool node; a write adds a new version, linked from the tool and from the
    version before it. A tool the registry does not know has no side effects.

    Raises:
        ValueError: An edge names a node the CFG does not have.
        GraphCycleError: The graph has a cycle.
    """
    pdg = nx.MultiDiGraph()
    for node_id, node in cfg.nodes(data="node"):
        if node.kind is not NodeKind.LLM:
            pdg.add_node(node_id, node=node)

    versions: dict[str, int | None] = {}
    for _, node in cfg.nodes(data="node"):  # in trace order, so side effects apply in call order
        if node.kind in (NodeKind.TOOL_NAME, NodeKind.TOOL_PARAM):
            _add_edge(pdg, Edge(node.id, tool_node_id(node.step), EdgeKind.DATA_FLOW, TRACE))
        elif node.kind is NodeKind.TOOL:
            observation = observation_node_id(node.step)
            _add_edge(pdg, Edge(node.id, observation, EdgeKind.DATA_FLOW, TRACE))
            entry = registry.tool(node.server, node.tool) if node.server and node.tool else None
            for effect in entry.side_effects if entry else []:
                _side_effect(pdg, versions, node, effect.data, effect.op)

    for edge in edges:
        for end in (edge.src, edge.dst):
            if end not in pdg:
                raise ValueError(f"edge {edge.src} -> {edge.dst}: no node {end!r} in the graph")
        _add_edge(pdg, edge)

    if not nx.is_directed_acyclic_graph(pdg):
        cycle = [src for src, _, _ in nx.find_cycle(pdg)]
        raise GraphCycleError(f"the PDG has a cycle: {' -> '.join(cycle + cycle[:1])}")
    return pdg


def to_node_link(graph: nx.MultiDiGraph) -> dict[str, Any]:
    """Return the graph as node-link JSON (``networkx.node_link_graph`` reads it back).

    Levels are written by name (``"L"``, ``"M"``, ``"H"``) and kinds by value, in insertion order,
    so the same session always gives the same document.
    """
    return {
        "directed": True,
        "multigraph": True,
        "graph": {},
        "nodes": [_jsonable(asdict(node)) for _, node in graph.nodes(data="node")],
        "edges": [
            {"source": src, "target": dst, "key": key, **_jsonable(_edge_fields(edge))}
            for src, dst, key, edge in graph.edges(keys=True, data="edge")
        ],
    }


def to_dot(document: dict[str, Any]) -> str:
    """Return a node-link document (from ``to_node_link``) as Graphviz DOT, for viewing."""
    lines = ["digraph pdg {", "  rankdir=LR;", "  node [shape=box, fontsize=10];"]
    for node in document["nodes"]:
        label = [node["id"]]
        if node["kind"] == NodeKind.TOOL.value:
            label.append(f"{node['server']}.{node['tool']}")
        style = _DOT_NODE[node["kind"]]
        lines.append(f"  {_dot_string(node['id'])} [label={_dot_string(*label)}, {style}];")
    for edge in document["edges"]:
        style = _DOT_EDGE[edge["kind"]]
        if edge["evidence"] != TRACE:
            style += f", label={_dot_string(edge['evidence'])}"
        src, dst = _dot_string(edge["source"]), _dot_string(edge["target"])
        lines.append(f"  {src} -> {dst} [{style}];")
    lines.append("}")
    return "\n".join(lines) + "\n"


_DOT_NODE = {
    NodeKind.SYSTEM_PROMPT.value: "style=filled, fillcolor=palegreen",
    NodeKind.USER_PROMPT.value: "style=filled, fillcolor=palegreen",
    NodeKind.LLM.value: "shape=ellipse",
    NodeKind.TOOL_NAME.value: "shape=note",
    NodeKind.TOOL_PARAM.value: "shape=note",
    NodeKind.TOOL.value: "style=filled, fillcolor=lightblue",
    NodeKind.OBSERVATION.value: "style=filled, fillcolor=lightyellow",
    NodeKind.DATA.value: "shape=cylinder",
    NodeKind.DESCRIPTOR.value: "style=filled, fillcolor=mistyrose",
}
_DOT_EDGE = {
    EdgeKind.CONTROL_FLOW.value: "color=gray",
    EdgeKind.CONTROL_DEP.value: "color=red",
    EdgeKind.DATA_FLOW.value: "color=black",
    EdgeKind.DATA_DEP.value: "color=blue, style=dashed",
}


def _trusted_nodes(session: Session) -> list[Node]:
    """Return a node per trusted input of the registration event, in order."""
    registration = next((e for e in session.proxy if e[ts.EVENT_TYPE] == "registration"), None)
    inputs = registration.get(ts.TRUSTED_INPUTS, []) if registration else []
    nodes, counts = [], {}
    for trusted in inputs:
        kind = trusted.get(ts.TRUSTED_INPUT_KIND)
        prefix = "system_prompt" if kind == "system_prompt" else "user_prompt"
        node_kind = NodeKind.SYSTEM_PROMPT if kind == "system_prompt" else NodeKind.USER_PROMPT
        n = counts.get(prefix, 0)
        counts[prefix] = n + 1
        nodes.append(
            Node(
                prompt_node_id(prefix, n),
                node_kind,
                0,
                value=trusted.get(ts.TRUSTED_INPUT_CONTENT),
                detail={"trusted_input_kind": kind},
            )
        )
    return nodes


def _descriptor_nodes(session: Session, registry: Registry) -> list[Node]:
    """Return a node per distinct descriptor; its step is the first call listed after it."""
    descriptors, _ = recorded_descriptors(session)  # check_descriptors reports the anomalies
    nodes = []
    for d in descriptors:
        entry = registry.tool(d.server, d.tool)
        pin = entry.pin if entry else None
        detail = {
            "sha256": d.sha256,
            "seq": d.seq,
            "pin": pin,
            "pinned": pin == f"sha256:{d.sha256}" if pin else None,
        }
        step = _calls_before(session, d.seq)
        nodes.append(
            Node(d.node_id, NodeKind.DESCRIPTOR, step, server=d.server, tool=d.tool, detail=detail)
        )
    return nodes


def _llm_node(llm_steps: list[Event], k: int, steps: list[Step]) -> Node:
    event = llm_steps[k]
    requested = [s.index for s in steps if s.llm_step is event]
    return Node(llm_node_id(k), NodeKind.LLM, requested[0] if requested else len(steps))


def _call_nodes(step: Step) -> list[Node]:
    """Return a call's nodes in control-flow order: name, parameters, tool, observation."""
    common = {"call_id": step.call_id, "server": step.server, "tool": step.tool}
    params = [
        Node(
            param_node_id(step.index, name),
            NodeKind.TOOL_PARAM,
            step.index,
            param=name,
            value=value,
            **common,
        )
        for name, value in call_arguments(step).items()
    ]
    return [
        Node(name_node_id(step.index), NodeKind.TOOL_NAME, step.index, value=step.tool, **common),
        *params,
        Node(tool_node_id(step.index), NodeKind.TOOL, step.index, **common),
        Node(
            observation_node_id(step.index),
            NodeKind.OBSERVATION,
            step.index,
            detail={"answered": step.response is not None or step.tool_result is not None},
            **common,
        ),
    ]


def _calls_before(session: Session, seq: int) -> int:
    """Return how many tool calls reached the proxy before proxy event ``seq``."""
    return sum(1 for s in session.steps if s.call is not None and s.call[ts.SEQ] < seq)


def _side_effect(
    pdg: nx.MultiDiGraph, versions: dict[str, int | None], tool: Node, entity: str, op: str
) -> None:
    current = data_node_id(entity, versions.get(entity))
    if current not in pdg:
        pdg.add_node(current, node=_data_node(current, entity, None, 0))
    if op == "read":
        _add_edge(pdg, Edge(current, tool.id, EdgeKind.DATA_FLOW, TRACE))
        return
    written = data_node_id(entity, tool.step)
    if written not in pdg:
        pdg.add_node(written, node=_data_node(written, entity, tool.step, tool.step))
        _add_edge(pdg, Edge(current, written, EdgeKind.DATA_FLOW, TRACE))
    _add_edge(pdg, Edge(tool.id, written, EdgeKind.DATA_FLOW, TRACE))
    versions[entity] = tool.step


def _data_node(node_id: str, entity: str, written_by: int | None, step: int) -> Node:
    return Node(node_id, NodeKind.DATA, step, detail={"entity": entity, "written_by": written_by})


def _add_edge(graph: nx.MultiDiGraph, edge: Edge) -> None:
    graph.add_edge(edge.src, edge.dst, edge=edge)


def _edge_fields(edge: Edge) -> dict[str, Any]:
    fields = asdict(edge)
    del fields["src"], fields["dst"]
    return fields


def _jsonable(value: Any) -> Any:
    """Return ``value`` with enums replaced: levels by name, other enums by value."""
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, Level):
        return value.name
    if isinstance(value, Enum):
        return value.value
    return value


def _dot_string(*lines: str) -> str:
    """Return the lines as one quoted DOT string, joined by DOT's line break."""
    escaped = [str(line).replace("\\", "\\\\").replace('"', '\\"') for line in lines]
    return '"' + "\\n".join(escaped) + '"'
