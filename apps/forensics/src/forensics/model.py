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

    ``origin`` says how ``actual`` was set: ``"assigned"`` from the registry, or ``"inferred"`` by
    propagation.
    """

    id: str
    kind: NodeKind
    step: int  # trace order; every edge points forward
    call_id: str | None = None
    tool: str | None = None
    param: str | None = None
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
    """A problem with the traces themselves, observed while reading them.

    An anomaly means the analysis may be incomplete where it applies; it is never evidence that
    nothing happened. ``kind`` is ``"trace_check"`` for a problem ``check_session`` found,
    ``"session_mismatch"`` when the two traces name different sessions, and ``"timeout"`` or
    ``"crash"`` for those proxy events. ``call_id`` names the tool call it concerns, if one.
    """

    kind: str
    message: str
    call_id: str | None = None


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
    """Analysis settings; ``forensics.toml`` overrides them from Phase 5.

    The analyzer fields are fixed by the plan: a local Ollama model by default, reasoning on,
    temperature 0.
    """

    provider: str = "ollama"
    model: str | None = None
    reasoning: bool = True
    temperature: float = 0.0
    include_model_text: bool = True
    transfer_execution_untrusted: bool = True
    cache_dir: Path = Path(".forensics-cache")


@dataclass
class Analysis:
    """The result of analyzing one session, as written to ``analysis.json``.

    Violations, incidents and the graph are filled in by later phases; until then they are empty.
    """

    session_id: str
    versions: dict[str, Any]
    anomalies: list[Anomaly] = field(default_factory=list)
    violations: list[dict[str, Any]] = field(default_factory=list)
    incidents: list[dict[str, Any]] = field(default_factory=list)
    unsourced: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    graph: dict[str, Any] = field(default_factory=dict)
