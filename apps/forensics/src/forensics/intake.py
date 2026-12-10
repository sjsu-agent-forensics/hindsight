"""Read a session's traces, report their problems, and join each tool call across both traces.

Everything here is observed from the trace files; nothing is inferred. A gap in the traces never
stops the analysis: it becomes an ``Anomaly``, and the step it affects keeps None for the missing
event. Only input that cannot be read at all raises ``IntakeError``.

Trace content is untrusted. It is parsed as JSON and kept as data; nothing in it is executed or
followed.
"""

import json
from pathlib import Path

import trace_schema as ts
from trace_schema.validate import check_events, read_session

from forensics.model import Anomaly, Event, Session, Step

# Proxy events that belong to one tool call, keyed by the call's tool-call ID.
_PROXY_CALL_EVENTS = ("call", "decision", "response", "timeout")


class IntakeError(Exception):
    """The session's traces cannot be read: a file is missing, or a line is not JSON."""


def load_session(session_dir: Path) -> Session:
    """Read the traces in ``session_dir`` and join them into a session.

    A missing agent trace is read as empty, so every proxy call is reported unmatched.

    Raises:
        IntakeError: The directory or its proxy trace does not exist, or a trace line is not
            valid JSON (for example, a last line cut short by a crash).
    """
    try:
        proxy, agent = read_session(session_dir)
    except (OSError, json.JSONDecodeError) as error:
        raise IntakeError(f"cannot read the traces in {session_dir}: {error}") from error
    return build_session(session_dir, proxy, agent)


def build_session(session_dir: Path, proxy: list[Event], agent: list[Event]) -> Session:
    """Join already-read proxy and agent events into a session.

    Raises:
        IntakeError: An event lacks an envelope field that every event must carry.
    """
    try:
        anomalies = [Anomaly("trace_check", problem) for problem in check_events(proxy, agent)]
        anomalies += _session_mismatch(proxy, agent)
        anomalies += _failure_events(proxy)
        steps = _join_steps(proxy, agent)
    except KeyError as error:
        raise IntakeError(f"an event in {session_dir} has no {error.args[0]!r} field") from error
    return Session(
        id=_session_id(proxy, agent),
        path=session_dir,
        proxy=proxy,
        agent=agent,
        steps=steps,
        anomalies=anomalies,
    )


def _join_steps(proxy: list[Event], agent: list[Event]) -> list[Step]:
    """Return one step per tool-call ID seen in either trace.

    Steps are ordered by the proxy ``call`` (what actually reached a server), then by the agent
    ``tool_call`` for calls the proxy never saw.
    """
    proxy_by_id = _first_by_call_id(proxy, _PROXY_CALL_EVENTS)
    agent_by_id = _first_by_call_id(agent, ("tool_call", "tool_result"))
    requested_in = _llm_step_by_call_id(agent)
    call_ids = [e[ts.TOOL_CALL_ID] for e in proxy if e[ts.EVENT_TYPE] == "call"]
    call_ids += [
        e[ts.TOOL_CALL_ID]
        for e in agent
        if e[ts.EVENT_TYPE] == "tool_call" and e[ts.TOOL_CALL_ID] not in call_ids
    ]
    steps = []
    for call_id in dict.fromkeys(i for i in call_ids if i is not None):
        found = proxy_by_id.get(call_id, {}) | agent_by_id.get(call_id, {})
        named = found.get("call") or found.get("tool_call") or {}
        steps.append(
            Step(
                index=len(steps),
                call_id=call_id,
                tool=named.get(ts.TOOL_NAME),
                server=(found.get("call") or {}).get(ts.SERVER),
                llm_step=requested_in.get(call_id),
                tool_call=found.get("tool_call"),
                tool_result=found.get("tool_result"),
                call=found.get("call"),
                decision=found.get("decision"),
                response=found.get("response"),
                timeout=found.get("timeout"),
            )
        )
    return steps


def _first_by_call_id(events: list[Event], types: tuple[str, ...]) -> dict[str, dict[str, Event]]:
    """Map each tool-call ID to its first event of each type in ``types``.

    A duplicate is already reported by ``check_events``; the first one is kept.
    """
    by_id: dict[str, dict[str, Event]] = {}
    for event in events:
        if event[ts.EVENT_TYPE] in types and event.get(ts.TOOL_CALL_ID) is not None:
            by_id.setdefault(event[ts.TOOL_CALL_ID], {}).setdefault(event[ts.EVENT_TYPE], event)
    return by_id


def _llm_step_by_call_id(agent: list[Event]) -> dict[str, Event]:
    """Map each tool-call ID to the model step whose output requested it."""
    requested_in = {}
    for event in agent:
        if event[ts.EVENT_TYPE] != "llm_step":
            continue
        for message in event.get(ts.OUTPUT_MESSAGES, []):
            for part in message.get("parts", []):
                if part.get("type") == "tool_call" and part.get("id"):
                    requested_in.setdefault(part["id"], event)
    return requested_in


def _session_mismatch(proxy: list[Event], agent: list[Event]) -> list[Anomaly]:
    """Report traces that name different sessions; ``check_events`` checks each trace alone."""
    ids = {e[ts.SESSION_ID] for e in proxy} | {e[ts.SESSION_ID] for e in agent}
    if len(ids) <= 1:
        return []
    return [Anomaly("session_mismatch", f"the traces name more than one session: {sorted(ids)}")]


def _failure_events(proxy: list[Event]) -> list[Anomaly]:
    """Report each upstream timeout and crash the proxy recorded."""
    anomalies = []
    for event in proxy:
        kind = event[ts.EVENT_TYPE]
        if kind == "timeout":
            message = f"call to {event.get(ts.SERVER)}/{event.get(ts.TOOL_NAME)} timed out"
            anomalies.append(Anomaly("timeout", message, event.get(ts.TOOL_CALL_ID)))
        elif kind == "crash":
            message = f"server {event.get(ts.SERVER)} failed for the rest of the session"
            anomalies.append(Anomaly("crash", message))
    return anomalies


def _session_id(proxy: list[Event], agent: list[Event]) -> str:
    """Return the session ID the proxy trace names, else the agent's, else an empty string."""
    for event in proxy + agent:
        return event[ts.SESSION_ID]
    return ""
