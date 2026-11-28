"""Shared records: labels, graph nodes and edges, the joined session, and the analysis.

Every record built from a trace says whether its content was observed in the trace or inferred by
the analysis. Trace content (tool results, descriptors, the model's text) is untrusted data: the
service reads and labels it, and never acts on it.
"""

from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

import trace_schema as ts

Event = dict[str, Any]


class Level(IntEnum):
    """A confidentiality or integrity level, ordered L < M < H."""

    L = 0
    M = 1
    H = 2


@dataclass(frozen=True)
class Label:
    """A node's confidentiality and integrity."""

    con: Level
    integ: Level


@dataclass(frozen=True)
class Requirement:
    """The labels a node may carry; None means no bound on that side."""

    min_integ: Level | None = None
    max_con: Level | None = None


class NodeKind(str, Enum):
    """What a graph node stands for."""

    SYSTEM_PROMPT = "system_prompt"
    USER_PROMPT = "user_prompt"
    LLM = "llm"  # CFG only
    TOOL_NAME = "tool_name"
    TOOL_PARAM = "tool_param"
    TOOL = "tool"
    OBSERVATION = "observation"
    DATA = "data"  # DFG and PDG only
    DESCRIPTOR = "descriptor"  # hindsight addition


class EdgeKind(str, Enum):
    """What a graph edge stands for."""

    CONTROL_FLOW = "control_flow"
    CONTROL_DEP = "control_dep"
    DATA_FLOW = "data_flow"
    DATA_DEP = "data_dep"


@dataclass
class Node:
    """A node of the session's graphs.

    ``step`` is the index of the tool call the node belongs to; a node from before a call (a prompt,
    a descriptor listed first, the model step that requested the call) has that call's index, and
    the model's last step has the number of calls. ``value`` is observed: a prompt's text or an
    argument's value as it reached the server; it is untrusted data. ``detail`` holds the other
    observed facts about the node. ``origin`` says how ``actual`` was set: ``"assigned"`` from the
    registry, or ``"inferred"`` by propagation.
    """

    id: str
    kind: NodeKind
    step: int  # trace order; every edge points forward
    call_id: str | None = None
    server: str | None = None
    tool: str | None = None
    param: str | None = None
    value: Any = None
    detail: dict[str, Any] = field(default_factory=dict)
    actual: Label | None = None
    required: Requirement | None = None
    origin: str | None = None  # "assigned" | "inferred"
    unsourced: bool = False
    integ_witness: list[str] = field(default_factory=list)
    con_witness: list[str] = field(default_factory=list)


@dataclass
class Edge:
    """A directed edge, with the evidence it rests on.

    ``evidence`` is ``"trace"`` (observed order), ``"exact_match"`` (a recorded provenance match),
    ``"id_resolution"`` (a short ID resolved through the registry) or ``"llm"`` (inferred by the
    dependency analyzer).
    """

    src: str
    dst: str
    kind: EdgeKind
    evidence: str  # "trace" | "exact_match" | "id_resolution" | "llm"
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Anomaly:
    """Something the analysis could not check, observed while reading the traces.

    An anomaly means the analysis may be incomplete where it applies; it is never evidence that
    nothing happened. ``kind`` is one of:

    - ``"trace_check"``: a problem ``check_session`` found.
    - ``"session_mismatch"``: the two traces name different sessions.
    - ``"timeout"``, ``"crash"``: those proxy events.
    - ``"unregistered_tool"``, ``"unpinned_tool"``: a recorded tool the registry does not list on
      its server, or lists without a pin, so its descriptor cannot be checked.
    - ``"unreadable_descriptors"``: a ``descriptors`` event with no readable tool list.
    - ``"unmatched_provenance"``, ``"unlabeled_tool"``, ``"unlabeled_server"``: see
      ``deps_exact`` and ``labels``.
    - ``"unattributed"``: a violation whose source attribution could not find.

    ``call_id`` names the tool call it concerns, if one.
    """

    kind: str
    message: str
    call_id: str | None = None


@dataclass(frozen=True)
class Violation:
    """A node that broke a security invariant.

    ``kind`` is ``"descriptor_changed"`` when a tool's recorded descriptor differs from its pinned
    hash; the label checks add their own kinds. ``node`` is the graph node that broke it and
    ``step`` the tool call's index, or None when the violation belongs to no tool call (descriptors
    are listed before any call). ``actual`` and ``required`` are the labels compared, for label
    checks; ``detail`` holds the observed values behind the finding. ``id`` (``"V1"``, ...) is set
    once every check has run, in the order the violations were found.
    """

    id: str = field(default="", kw_only=True)
    kind: str
    node: str
    step: int | None
    actual: dict[str, Any] | None = None
    required: dict[str, Any] | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Trail:
    """One source a violation's label came from, and the path from it to the violation.

    Inferred: it follows the witnesses label propagation recorded. ``side`` is the label side
    followed, ``"integ"`` or ``"con"``. ``source`` is the node whose own assigned label set that
    side; ``source_class`` is ``"tool_response"`` (a tool's result), ``"descriptor"`` (a tool's
    descriptor), ``"not_compromise"`` (a user or system prompt: kept for false-positive review) or
    ``"unclassified"`` (any other node, which the current labels never produce). ``nodes`` runs
    from the source to the violation's node. ``confidence`` is the weakest link on the path
    (``"exact_match"`` > ``"id_resolution"`` > ``"llm"`` > ``"unsourced"``).
    ``cross_tool_chain`` is true when the path goes through another tool call's result on the way.
    """

    side: str
    source: str
    source_class: str
    nodes: tuple[str, ...]
    confidence: str
    cross_tool_chain: bool


@dataclass(frozen=True)
class Attribution:
    """Where one violation came from: a trail per source its witnesses lead back to.

    ``trails`` is empty only when the witnesses lead nowhere (a node missing from the graph, or a
    violation kind with no label side); the analysis then reports an ``unattributed`` anomaly, so
    the gap is never read as "no source".
    """

    violation: str
    node: str
    trails: tuple[Trail, ...]


@dataclass(frozen=True)
class Incident:
    """The violations that one source caused, as written to the report.

    ``source`` is ``{"node", "class", "server", "tool", "call_id"}``; ``violations`` lists the
    violation ids in report order; ``paths`` maps each violation id to its trails from this source
    (``{"side", "nodes", "confidence", "cross_tool_chain"}``). ``confidence`` is the strongest of
    those trails' confidences: the incident is as well evidenced as its best-evidenced violation.
    ``cross_tool_chain`` is true when any of its trails is one.
    """

    id: str
    source: dict[str, Any]
    cross_tool_chain: bool
    violations: list[str]
    paths: dict[str, list[dict[str, Any]]]
    confidence: str


@dataclass
class Step:
    """One tool call, joined across both traces on its tool-call ID.

    Every field is observed. Any event missing from the traces is None, and the gap is also reported
    as an anomaly, so later phases see an incomplete step rather than a missing one. ``index`` is
    the step's position in the session, from 0.
    """

    index: int
    call_id: str
    tool: str | None
    server: str | None  # the server's name in the interposer config
    llm_step: Event | None  # the agent's model step that requested the call
    tool_call: Event | None  # agent
    tool_result: Event | None  # agent
    call: Event | None  # proxy
    decision: Event | None  # proxy
    response: Event | None  # proxy
    timeout: Event | None  # proxy

    @property
    def context_call_ids(self) -> list[str]:
        """Return the tool calls whose results the model had seen when it made this one."""
        return self.tool_call.get(ts.CONTEXT_TOOL_CALL_IDS, []) if self.tool_call else []


@dataclass
class Session:
    """One session's traces, as read, and its tool calls joined into steps."""

    id: str
    path: Path
    proxy: list[Event]
    agent: list[Event]
    steps: list[Step]
    anomalies: list[Anomaly]


@dataclass
class Settings:
    """Analysis settings, from ``forensics.toml`` (``forensics.config.load_settings``).

    ``registry_dir`` holds the registry YAML; None means the app's own ``registry/``. ``analyzer``
    turns the model-based dependency analyzer on; off, the analysis is the exact edges alone and
    calls no model. The analyzer fields are fixed by the plan: a local Ollama model by default,
    reasoning on, temperature 0. ``model`` None means the provider's default model. ``cache_dir``
    None means ``.forensics-cache/`` at the repo root; with ``cache_only`` a decision missing from
    the cache is recorded as unresolved instead of calling the model (tests use this).
    """

    registry_dir: Path | None = None
    analyzer: bool = True
    provider: str = "ollama"
    model: str | None = None
    base_url: str | None = None
    reasoning: bool = True
    temperature: float = 0.0
    include_model_text: bool = True
    transfer_execution_untrusted: bool = True
    cache_dir: Path | None = None
    cache_only: bool = False


@dataclass
class Analysis:
    """The result of analyzing one session, as written to ``analysis.json``.

    ``unresolved`` lists the tool calls the dependency analyzer could not decide, each with its call
    id, step and reason; their inferred edges are missing, never assumed absent. ``incidents``
    groups the violations by the source they were attributed to.
    """

    session_id: str
    versions: dict[str, Any]
    anomalies: list[Anomaly] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)
    incidents: list[Incident] = field(default_factory=list)
    unsourced: list[str] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    graph: dict[str, Any] = field(default_factory=dict)
