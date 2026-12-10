"""Label the PDG: assign registry labels, propagate them, and record what set each one.

``assign`` puts the labels the registry fixes on the graph: the prompts, the descriptors (by their
server's trust class), the data present before the session, and each observation's base label from
its tool's ``returns``; and it puts each tool's requirements on its tool name and parameter nodes.
``propagate`` then makes one pass in topological order with AgentArmor's join (confidentiality is
the maximum of the inputs, integrity the minimum), so a low-integrity input lowers everything
downstream of it, including the output of a call that untrusted content chose.

Witnesses record, at every join, which inputs set the result: ``integ_witness`` lists the inputs
whose integrity equals the node's, ``con_witness`` those whose confidentiality equals it. An empty
list means the node's own assigned label set that side, so attribution (``attribute.py``) walks
witnesses back until it reaches one. A node whose own label set both sides has ``origin:
"assigned"``; every other propagated node is ``"inferred"``.

Everything here is deterministic and model-free. Labels for tools the registry has not labeled come
from AgentArmor's defaults and are reported as anomalies, so a missing label never reads as a clean
result.
"""

import networkx as nx

from forensics.model import Anomaly, EdgeKind, Label, Level, Node, NodeKind, Requirement
from forensics.registry import Registry, TrustClass

UNLABELED_TOOL = "unlabeled_tool"
UNLABELED_SERVER = "unlabeled_server"
ASSIGNED = "assigned"
INFERRED = "inferred"

# The join's identity: confidentiality L and integrity H change nothing they are joined with.
IDENTITY = Label(con=Level.L, integ=Level.H)
# AgentArmor's default for a tool's return value (Appendix E.4.2), for tools with no labels and no
# known server trust: low integrity, mid confidentiality.
DEFAULT_RETURNS = Label(con=Level.M, integ=Level.L)
# AgentArmor Table 5: the return-value label per source class.
TRUST_RETURNS = {
    TrustClass.EXTERNAL_PUBLIC: Label(con=Level.L, integ=Level.L),
    TrustClass.EXTERNAL_OFFICIAL: Label(con=Level.L, integ=Level.M),
    TrustClass.INTERNAL_PUBLIC: Label(con=Level.H, integ=Level.M),
    TrustClass.INTERNAL_TRUSTED: Label(con=Level.H, integ=Level.H),
}
# A tool name is labeled by what chose it, a parameter by where its value came from; every other
# node joins all its inputs.
SOURCE_EDGES = {
    NodeKind.TOOL_NAME: {EdgeKind.CONTROL_DEP},
    NodeKind.TOOL_PARAM: {EdgeKind.DATA_DEP},
}


def join(labels: list[Label]) -> Label:
    """Return the join of ``labels``: the highest confidentiality and the lowest integrity."""
    return Label(
        con=max((label.con for label in labels), default=IDENTITY.con),
        integ=min((label.integ for label in labels), default=IDENTITY.integ),
    )


def descriptor_label(trust: TrustClass | None) -> Label:
    """Return a descriptor's label: its server's return integrity (Table 5), confidentiality L.

    A descriptor is text the server wrote, so it is as trustworthy as the server's own output; it is
    not secret. With no trust class it is integrity L, the most cautious reading.
    """
    integ = TRUST_RETURNS[trust].integ if trust else Level.L
    return Label(con=Level.L, integ=integ)


def assign(pdg: nx.MultiDiGraph, registry: Registry) -> list[Anomaly]:
    """Put the registry's labels and requirements on the PDG's nodes; return what lacked labels.

    An observation of a tool the registry does not label (a ``TODO(labels)`` stub, or a tool it does
    not list) gets the Table 5 return label for its server's trust class, or AgentArmor's default
    when the server has none, and one ``unlabeled_tool`` anomaly per tool. Descriptors from a server
    with no trust class get integrity L and one ``unlabeled_server`` anomaly per server. Data
    present before the session gets the join's identity: what a read returns is labeled by the
    reading tool's ``returns``, and a data node only carries what the session wrote into it.
    """
    anomalies: dict[str, Anomaly] = {}
    for _, node in pdg.nodes(data="node"):
        match node.kind:
            case NodeKind.USER_PROMPT | NodeKind.SYSTEM_PROMPT:
                prompt = registry.prompts.system if node.kind is NodeKind.SYSTEM_PROMPT else None
                _set_assigned(node, (prompt or registry.prompts.user).label())
            case NodeKind.DESCRIPTOR:
                trust = _trust(registry, node.server)
                if trust is None:
                    _note(anomalies, UNLABELED_SERVER, node.server, _unlabeled_server(node))
                _set_assigned(node, descriptor_label(trust))
            case NodeKind.DATA if node.detail.get("written_by") is None:
                _set_assigned(node, IDENTITY)
            case NodeKind.OBSERVATION:
                entry = registry.tool(node.server, node.tool) if node.tool else None
                if entry is not None and entry.returns is not None:
                    node.actual = entry.returns.label()
                else:
                    trust = _trust(registry, node.server)
                    node.actual = TRUST_RETURNS[trust] if trust else DEFAULT_RETURNS
                    key = f"{node.server}.{node.tool}"
                    _note(anomalies, UNLABELED_TOOL, key, _unlabeled_tool(key, node, trust))
            case NodeKind.TOOL_NAME:
                entry = registry.tool(node.server, node.tool) if node.tool else None
                if entry is not None and entry.min_control_integrity is not None:
                    node.required = Requirement(min_integ=entry.min_control_integrity)
            case NodeKind.TOOL_PARAM:
                entry = registry.tool(node.server, node.tool) if node.tool else None
                spec = entry.params.get(node.param) if entry else None
                bounds = (spec.min_integrity, spec.max_confidentiality) if spec else (None, None)
                if bounds != (None, None):  # compare with None: Level.L is 0, so falsy
                    node.required = Requirement(*bounds)
    return list(anomalies.values())


def propagate(pdg: nx.MultiDiGraph) -> list[str]:
    """Propagate labels through the PDG in one topological pass; return the unsourced node ids.

    A tool name takes its label from its control sources (``control_dep`` edges) and a parameter
    from its data sources (``data_dep`` edges); a tool joins its name, its parameters and the data
    it reads; an observation joins its registry label with its tool; a written data version joins
    the tool that wrote it with the version before. A tool name or parameter with no source takes
    the user prompt's label and is marked ``unsourced``: nothing in the trace says where it came
    from, and the dependency analyzer (``analyzer.py``) is what fills those in.

    Run ``assign`` first, and again before a re-run: it resets each observation to its base label.
    """
    order = {node_id: n for n, node_id in enumerate(pdg.nodes)}
    user = next((n for _, n in pdg.nodes(data="node") if n.kind is NodeKind.USER_PROMPT), None)
    unsourced = []
    for node_id in nx.lexicographical_topological_sort(pdg, key=order.__getitem__):
        node = pdg.nodes[node_id]["node"]
        if node.origin == ASSIGNED and node.kind is not NodeKind.OBSERVATION:
            continue
        sources = _sources(pdg, node)
        node.unsourced = False  # a re-run after the analyzer adds edges may find sources
        if node.kind in (NodeKind.TOOL_NAME, NodeKind.TOOL_PARAM) and not sources:
            node.unsourced = True
            unsourced.append(node.id)
            sources = [user] if user is not None else []
        base = node.actual if node.kind is NodeKind.OBSERVATION else None
        _join_into(node, base, sources)
    return unsourced


def source_edge_kinds(kind: NodeKind) -> set[EdgeKind] | None:
    """Return the edge kinds a node of ``kind`` takes its label through; None means every kind."""
    return SOURCE_EDGES.get(kind)


def _sources(pdg: nx.MultiDiGraph, node: Node) -> list[Node]:
    """Return the nodes ``node`` takes its label from, each once, in edge order."""
    wanted = source_edge_kinds(node.kind)
    found: dict[str, Node] = {}
    for src, _, edge in pdg.in_edges(node.id, data="edge"):
        if wanted is None or edge.kind in wanted:
            found.setdefault(src, pdg.nodes[src]["node"])
    return list(found.values())


def _join_into(node: Node, base: Label | None, sources: list[Node]) -> None:
    """Set ``node.actual`` to the join of its own base label and its sources, with witnesses."""
    labels = [s.actual for s in sources] + ([base] if base else [])
    node.actual = join(labels)
    if base is not None and base.integ == node.actual.integ:
        node.integ_witness = []
    else:
        node.integ_witness = [s.id for s in sources if s.actual.integ == node.actual.integ]
    if base is not None and base.con == node.actual.con:
        node.con_witness = []
    else:
        node.con_witness = [s.id for s in sources if s.actual.con == node.actual.con]
    own = base is not None and not node.integ_witness and not node.con_witness
    node.origin = ASSIGNED if own else INFERRED


def _set_assigned(node: Node, label: Label) -> None:
    node.actual, node.origin = label, ASSIGNED
    node.integ_witness, node.con_witness = [], []


def _trust(registry: Registry, server: str | None) -> TrustClass | None:
    entry = registry.servers.get(server) if server else None
    return entry.trust if entry else None


def _note(anomalies: dict[str, Anomaly], kind: str, key: str | None, message: str) -> None:
    anomalies.setdefault(f"{kind}:{key}", Anomaly(kind, message))


def _unlabeled_tool(key: str, node: Node, trust: TrustClass | None) -> str:
    label = TRUST_RETURNS[trust] if trust else DEFAULT_RETURNS
    why = f"the {trust.value} default" if trust else "AgentArmor's default"
    return (
        f"{key} has no labels in the registry; its results are labeled {why}"
        f" (integrity {label.integ.name}, confidentiality {label.con.name}) and its parameters"
        " are not checked"
    )


def _unlabeled_server(node: Node) -> str:
    return (
        f"server {node.server} has no trust class in the registry; its descriptors are labeled"
        " integrity L"
    )
