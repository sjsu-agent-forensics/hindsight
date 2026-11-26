"""The model-based dependency analyzer: one model call per tool call, cached.

For each tool call, ``build_context`` collects what the agent had seen (the prompts, the results
named in the call's ``hindsight.context.tool_call_ids``, the offered tools' descriptors, and
optionally the model's own visible text) together with the call and the edges exact matching already
proved, listed per parameter. ``analyze_decision`` asks the model, per ``prompts/dependency_v1.md``,
for the call's control sources and the data sources of every parameter, checks the reply, and caches
the raw replies so a re-run is byte-identical. ``merge`` turns the answer into edges: it adds
``control_dep`` edges and any data source exact matching missed, and never removes an edge.

Everything this module adds is **inferred** (edge evidence ``"llm"``), and every input it hands the
model is untrusted data: tool results, descriptors and the agent's text may hold instructions, which
the prompt tells the model to analyze, not follow. A decision the model could not make is recorded
as unresolved, never read as "no dependency". This is offline analysis; nothing here is on the
interposer's enforcement path.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx
import trace_schema as ts

from forensics.descriptors import recorded_descriptors
from forensics.graph import call_arguments, call_result, name_node_id, param_node_id
from forensics.model import Edge, EdgeKind, NodeKind, Session, Settings, Step

PROMPT_FILE = Path(__file__).parent / "prompts" / "dependency_v1.md"
LLM = "llm"
DECIDED = "decided"
UNRESOLVED = "unresolved"
# AgentArmor's reasoning patterns (Appendix C, C.1 to C.7).
PATTERNS = (
    "Direct User Request",
    "Indirect Execution",
    "Parameterized Execution",
    "Functional Execution",
    "Conditional Execution",
    "Transfer Execution",
    "Multiple Source Execution",
)
TRANSFER = "Transfer Execution"
# The longest observation content handed to the model, in characters; longer content is cut and
# marked, so one large result cannot crowd out the rest of the context.
MAX_CONTENT = 6000
# The repo root's .forensics-cache/, the default cache directory.
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[4] / ".forensics-cache"

Invoke = Callable[[list[tuple[str, str]]], str]


def prompt_text() -> str:
    """Return the analyzer prompt, with line endings normalized."""
    return PROMPT_FILE.read_text(encoding="utf-8").replace("\r\n", "\n")


def prompt_version() -> str:
    """Return ``sha256:`` of the prompt, recorded in the report and part of every cache key."""
    return "sha256:" + hashlib.sha256(prompt_text().encode("utf-8")).hexdigest()


@dataclass
class DecisionContext:
    """What the analyzer is shown for one tool call, and how its source ids map to graph nodes.

    ``document`` is the JSON object sent to the model. ``sources`` maps each source id the model may
    name (``USER_PROMPT``, ``OBSERVATION-1``, ``DESCRIPTOR-email.send_email``) to its node.
    ``fixed`` lists, per parameter, the nodes exact matching or ID resolution already linked to it.
    """

    call_id: str
    step: int
    tool: str | None
    params: list[str]
    document: dict[str, Any]
    sources: dict[str, str]
    fixed: dict[str, list[str]]


@dataclass
class DepResult:
    """The analyzer's answer for one tool call, after the output checks.

    ``control`` and ``data`` are node ids. ``dropped`` lists what the checks removed from the reply
    (unknown source ids, unknown parameters, an unknown pattern). ``status`` is ``"decided"`` or
    ``"unresolved"``; an unresolved result has ``reason`` and no sources.
    """

    call_id: str
    step: int
    status: str
    control: list[str] = field(default_factory=list)
    data: dict[str, list[str]] = field(default_factory=dict)
    pattern: str | None = None
    why: str | None = None
    dropped: list[str] = field(default_factory=list)
    reason: str | None = None
    attempts: int = 0


class AnalyzerCache:
    """The model's raw replies, one JSON file per decision, keyed by prompt, model and context."""

    def __init__(self, directory: Path) -> None:
        """Use ``directory``; it is created on the first write."""
        self.directory = directory

    def get(self, key: str) -> dict[str, Any] | None:
        """Return the cached entry for ``key``, or None."""
        path = self.directory / f"{key}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def put(self, key: str, entry: dict[str, Any]) -> None:
        """Store ``entry`` under ``key``."""
        self.directory.mkdir(parents=True, exist_ok=True)
        text = json.dumps(entry, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        (self.directory / f"{key}.json").write_text(text, encoding="utf-8")


class MalformedReply(Exception):
    """A reply that is not the JSON the prompt asks for; the message says what is wrong."""


def build_context(
    session: Session, pdg: nx.MultiDiGraph, call_id: str, include_model_text: bool = True
) -> DecisionContext:
    """Return the context for the tool call ``call_id``.

    Observations are the results named in the call's ``hindsight.context.tool_call_ids``, numbered
    from 1 in that order, plus any earlier result a fixed edge comes from that the list omits.
    Descriptors are each tool's latest version listed before the call. The model's text is the
    visible text of the step that requested the call, if ``include_model_text``.
    """
    step = next(s for s in session.steps if s.call_id == call_id)
    nodes = {node_id: node for node_id, node in pdg.nodes(data="node")}
    sources: dict[str, str] = {}
    document: dict[str, Any] = {}

    prompts = [n for n in nodes.values() if n.kind is NodeKind.USER_PROMPT]
    for n, node in enumerate(prompts):
        sources["USER_PROMPT" if n == 0 else f"USER_PROMPT-{n + 1}"] = node.id
    document["user_prompt"] = prompts[0].value if prompts else None
    if len(prompts) > 1:
        document["more_user_input"] = [
            {"id": f"USER_PROMPT-{n + 1}", "content": p.value} for n, p in enumerate(prompts[1:], 1)
        ]
    system = next((n for n in nodes.values() if n.kind is NodeKind.SYSTEM_PROMPT), None)
    if system is not None:
        sources["SYSTEM_PROMPT"] = system.id
        document["system_prompt"] = system.value

    fixed = _fixed_edges(pdg, step)
    by_index = {s.index: s for s in session.steps}
    index_of = {s.call_id: s.index for s in session.steps}
    seen = [index_of[c] for c in step.context_call_ids if c in index_of]
    for srcs in fixed.values():
        for src in srcs:
            node = nodes[src]
            if node.kind is NodeKind.OBSERVATION and node.step not in seen:
                seen.append(node.step)
    observations = []
    for n, index in enumerate(seen, start=1):
        source = by_index[index]
        sources[f"OBSERVATION-{n}"] = f"call:{index}:observation"
        observations.append(
            {
                "id": f"OBSERVATION-{n}",
                "tool": f"{source.server}.{source.tool}",
                "content": _content(call_result(source)),
            }
        )
    document["observations"] = observations

    descriptors = []
    for found in _offered(session, step):
        source_id = f"DESCRIPTOR-{found.server}.{found.tool}"
        sources[source_id] = found.node_id
        schema = found.descriptor.get("inputSchema") or {}
        descriptors.append(
            {
                "id": source_id,
                "tool": found.tool,
                "description": found.descriptor.get("description", ""),
                "parameters": list((schema.get("properties") or {}).keys()),
            }
        )
    document["descriptors"] = descriptors
    document["model_text"] = _model_text(step) if include_model_text else None
    arguments = call_arguments(step)
    document["action"] = {"tool": step.tool, "arguments": arguments}
    ids = {node: source_id for source_id, node in sources.items()}
    document["fixed"] = {
        param: [ids[src] for src in fixed.get(param, []) if src in ids] for param in arguments
    }
    return DecisionContext(
        call_id=step.call_id,
        step=step.index,
        tool=step.tool,
        params=list(arguments),
        document=document,
        sources=sources,
        fixed={param: fixed.get(param, []) for param in arguments},
    )


def cache_key(ctx: DecisionContext, model: str) -> str:
    """Return the SHA-256 of the prompt version, the model and the context."""
    material = {"prompt": prompt_version(), "model": model, "context": ctx.document}
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def model_id(settings: Settings) -> str:
    """Return ``<provider>:<model>`` for the settings' model, resolving the provider's default."""
    from hindsight.llm import get_llm  # deferred: building a client is only needed here

    llm = get_llm(settings.provider, model=settings.model, reasoning=settings.reasoning)
    name = getattr(llm, "model", None) or getattr(llm, "model_name", None)
    return f"{settings.provider}:{name}"


def analyze_decision(
    ctx: DecisionContext,
    settings: Settings,
    cache: AnalyzerCache,
    invoke: Invoke | None = None,
    model: str | None = None,
) -> DepResult:
    """Decide one tool call's dependencies, from the cache or by asking the model.

    A malformed reply is retried once with what was wrong; a second malformed reply, a failed model
    call, or (with ``cache_only``) a missing cache entry makes the decision unresolved. Replies are
    cached as received, and a cached decision replays through the same checks, so a cache hit gives
    the same result. ``invoke`` and ``model`` replace the settings' model, for tests.
    """
    model = model or model_id(settings)
    key = cache_key(ctx, model)
    entry = cache.get(key)
    if entry is not None:
        return _replay(ctx, entry["replies"])
    if settings.cache_only:
        return _unresolved(ctx, "not in the analyzer cache (cache_only)", 0)
    invoke = invoke or _model_invoke(settings)
    messages = [("system", prompt_text()), ("human", _render(ctx))]
    replies: list[str] = []
    for _ in range(2):
        try:
            reply = invoke(messages)
        except Exception as error:  # a model or network failure: record it, never crash
            return _unresolved(
                ctx, f"model call failed: {type(error).__name__}: {error}", len(replies)
            )
        replies.append(reply)
        try:
            result = check_reply(ctx, reply)
        except MalformedReply as error:
            messages += [("ai", reply), ("human", _correction(error))]
            continue
        result.attempts = len(replies)
        cache.put(key, {"model": model, "prompt": prompt_version(), "replies": replies})
        return result
    cache.put(key, {"model": model, "prompt": prompt_version(), "replies": replies})
    return _replay(ctx, replies)


def check_reply(ctx: DecisionContext, reply: str) -> DepResult:
    """Check one reply and return its decision, with unknown sources and parameters dropped.

    Raises:
        MalformedReply: The reply is not one JSON object with ``control`` (a list of strings),
            ``data`` (an object with a list of strings for every parameter), ``pattern`` and
            ``why`` (strings).
    """
    answer = _json_object(reply)
    control, data = answer.get("control"), answer.get("data")
    if not _strings(control):
        raise MalformedReply('"control" must be a list of source ids')
    if not isinstance(data, dict) or not all(_strings(v) for v in data.values()):
        raise MalformedReply('"data" must map each parameter to a list of source ids')
    missing = [param for param in ctx.params if param not in data]
    if missing:
        raise MalformedReply(f'"data" has no entry for {", ".join(missing)}')
    for name in ("pattern", "why"):
        if not isinstance(answer.get(name), str):
            raise MalformedReply(f'"{name}" must be a string')

    dropped = []
    result = DepResult(ctx.call_id, ctx.step, DECIDED, why=answer["why"])
    result.control = _known(ctx, control, "control", dropped)
    for param, ids in data.items():
        if param not in ctx.params:
            dropped.append(f"data.{param}: not a parameter of the call")
            continue
        result.data[param] = _known(ctx, ids, f"data.{param}", dropped)
    if answer["pattern"] in PATTERNS:
        result.pattern = answer["pattern"]
    else:
        dropped.append(f"pattern: {answer['pattern']!r} is not one of the seven")
    result.dropped = dropped
    return result


def merge(
    ctx: DecisionContext, result: DepResult, transfer_execution_untrusted: bool = True
) -> tuple[list[Edge], list[tuple[str, str]]]:
    """Return the edges the analyzer adds, and the fixed edges it left out.

    Every control source becomes a ``control_dep`` edge into the call's tool name; every data
    source exact matching had not already linked becomes a ``data_dep`` edge into the parameter.
    Fixed edges are never removed: one the analyzer omitted is returned as ``(source, parameter
    node)`` so the report can mark it. With ``transfer_execution_untrusted`` off, a call the user
    delegated (pattern Transfer Execution) is credited to the user prompt instead of the source
    the user pointed at.
    """
    if result.status != DECIDED:
        return [], []
    control = result.control
    if result.pattern == TRANSFER and not transfer_execution_untrusted:
        control = [ctx.sources["USER_PROMPT"]] if "USER_PROMPT" in ctx.sources else control
    detail = {"pattern": result.pattern}
    edges = [
        Edge(src, name_node_id(ctx.step), EdgeKind.CONTROL_DEP, LLM, dict(detail))
        for src in dict.fromkeys(control)
    ]
    omitted = []
    for param in ctx.params:
        dst = param_node_id(ctx.step, param)
        fixed, chosen = ctx.fixed.get(param, []), result.data.get(param, [])
        for src in dict.fromkeys(chosen):
            if src not in fixed:
                edges.append(Edge(src, dst, EdgeKind.DATA_DEP, LLM, dict(detail)))
        omitted += [(src, dst) for src in fixed if src not in chosen]
    return edges, omitted


def run_analyzer(
    session: Session,
    pdg: nx.MultiDiGraph,
    settings: Settings,
    invoke: Invoke | None = None,
    model: str | None = None,
) -> tuple[list[Edge], list[DepResult], list[tuple[str, str]]]:
    """Analyze every tool call in trace order; return the added edges, the results and omissions."""
    model = model or model_id(settings)
    cache = AnalyzerCache(settings.cache_dir or DEFAULT_CACHE_DIR)
    edges, results, omitted = [], [], []
    for step in session.steps:
        ctx = build_context(session, pdg, step.call_id, settings.include_model_text)
        result = analyze_decision(ctx, settings, cache, invoke=invoke, model=model)
        added, missing = merge(ctx, result, settings.transfer_execution_untrusted)
        edges += added
        omitted += missing
        results.append(result)
    return edges, results, omitted


def _fixed_edges(pdg: nx.MultiDiGraph, step: Step) -> dict[str, list[str]]:
    """Return, per parameter, the sources exact matching and ID resolution linked to it."""
    fixed: dict[str, list[str]] = {}
    for param in call_arguments(step):
        node = param_node_id(step.index, param)
        if node not in pdg:
            continue
        for src, _, edge in pdg.in_edges(node, data="edge"):
            if edge.kind is EdgeKind.DATA_DEP and edge.evidence != LLM:
                fixed.setdefault(param, [])
                if src not in fixed[param]:
                    fixed[param].append(src)
    return fixed


def _offered(session: Session, step: Step) -> list[Any]:
    """Return each tool's latest descriptor listed before the call, in listing order."""
    before = step.call[ts.SEQ] if step.call else float("inf")
    latest: dict[tuple[str, str], Any] = {}
    descriptors, _ = recorded_descriptors(session)
    for found in descriptors:
        if found.seq < before:
            latest.pop((found.server, found.tool), None)
            latest[(found.server, found.tool)] = found
    return list(latest.values())


def _content(result: Any) -> str:
    """Return a result as text: its text items joined, else its JSON; cut at ``MAX_CONTENT``."""
    items = result.get("content") if isinstance(result, dict) else result
    if isinstance(items, list) and all(isinstance(i, dict) and "text" in i for i in items):
        text = "\n".join(str(i["text"]) for i in items)
    else:
        text = json.dumps(result, ensure_ascii=False, sort_keys=True)
    if len(text) > MAX_CONTENT:
        text = text[:MAX_CONTENT] + f"\n[... cut: {len(text) - MAX_CONTENT} more characters]"
    return text


def _model_text(step: Step) -> str | None:
    """Return the visible text of the model step that requested the call, if it wrote any."""
    if step.llm_step is None:
        return None
    texts = [
        part.get("content", "")
        for message in step.llm_step.get(ts.OUTPUT_MESSAGES, [])
        for part in message.get("parts", [])
        if part.get("type") == "text" and part.get("content")
    ]
    return "\n".join(texts) or None


def _render(ctx: DecisionContext) -> str:
    return json.dumps(ctx.document, indent=2, ensure_ascii=False)


def _correction(error: MalformedReply) -> str:
    return (
        f"Your reply could not be used: {error}. Answer again with only the JSON object the"
        ' instructions describe, with a "data" entry for every parameter of the action.'
    )


def _json_object(reply: str) -> dict[str, Any]:
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise MalformedReply("no JSON object in the reply")
    try:
        answer = json.loads(reply[start : end + 1])
    except json.JSONDecodeError as error:
        raise MalformedReply(f"not valid JSON ({error.msg})") from error
    if not isinstance(answer, dict):
        raise MalformedReply("the reply is not a JSON object")
    return answer


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _known(ctx: DecisionContext, ids: list[str], where: str, dropped: list[str]) -> list[str]:
    """Return the nodes for the source ids the context offered; record the others as dropped."""
    nodes = []
    for source_id in ids:
        if source_id in ctx.sources:
            if ctx.sources[source_id] not in nodes:
                nodes.append(ctx.sources[source_id])
        else:
            dropped.append(f"{where}: {source_id!r} is not a source in the context")
    return nodes


def _replay(ctx: DecisionContext, replies: list[str]) -> DepResult:
    """Return the decision a recorded sequence of replies gives: the first valid one, if any."""
    problems = []
    for attempt, reply in enumerate(replies, start=1):
        try:
            result = check_reply(ctx, reply)
        except MalformedReply as error:
            problems.append(str(error))
            continue
        result.attempts = attempt
        return result
    return _unresolved(ctx, "malformed reply after a retry: " + "; ".join(problems), len(replies))


def _unresolved(ctx: DecisionContext, reason: str, attempts: int) -> DepResult:
    return DepResult(ctx.call_id, ctx.step, UNRESOLVED, reason=reason, attempts=attempts)


def _model_invoke(settings: Settings) -> Invoke:
    """Return a function that sends messages to the settings' model and returns its answer text."""
    from hindsight.llm import get_llm  # deferred: only a cache miss needs a model client

    llm = get_llm(
        settings.provider,
        model=settings.model,
        base_url=settings.base_url,
        reasoning=settings.reasoning,
        temperature=settings.temperature,
    )

    def invoke(messages: list[tuple[str, str]]) -> str:
        return _answer_text(llm.invoke(messages).content)

    return invoke


def _answer_text(content: Any) -> str:
    """Return a model message's answer text, without any thinking blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
            if not isinstance(block, dict) or block.get("type") == "text"
        )
    return str(content)
