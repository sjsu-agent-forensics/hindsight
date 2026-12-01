"""Check that session traces are complete, ordered and joinable.

The validator reports missing evidence as a problem rather than treating it as a successful or clean
result.
"""

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import trace_schema as ts

Event = dict[str, Any]

_REQUIRED: dict[str, tuple[str, ...]] = {
    "registration": (ts.TRUSTED_INPUTS, ts.RULES, ts.EXTRACTION),
    "user_turn": (ts.TURN_ID, ts.INPUT_MESSAGES),
    "llm_step": (
        ts.TURN_ID,
        ts.STEP_ID,
        ts.INPUT_MESSAGES,
        ts.OUTPUT_MESSAGES,
        ts.STATUS,
    ),
    "tool_call": (
        ts.TURN_ID,
        ts.STEP_ID,
        ts.TOOL_NAME,
        ts.TOOL_CALL_ID,
        ts.TOOL_CALL_ARGUMENTS,
        ts.STATUS,
    ),
    "tool_result": (ts.TOOL_CALL_ID, ts.STATUS),
    "call": (
        ts.TOOL_NAME,
        ts.TOOL_CALL_ID,
        ts.JSONRPC_REQUEST_ID,
        ts.TOOL_CALL_ARGUMENTS,
        ts.PAYLOAD,
        ts.STATUS,
    ),
    "decision": (
        ts.TOOL_CALL_ID,
        ts.JSONRPC_REQUEST_ID,
        ts.DECISION,
        ts.RULE_IDS,
        ts.PROVENANCE_MATCHES,
        ts.STATUS,
    ),
    "response": (
        ts.TOOL_CALL_ID,
        ts.JSONRPC_REQUEST_ID,
        ts.PAYLOAD,
        ts.STATUS,
    ),
    "timeout": (ts.MCP_SESSION_ID, ts.SERVER, ts.ERROR_TYPE, ts.STATUS),
    "crash": (ts.MCP_SESSION_ID, ts.SERVER, ts.ERROR_TYPE, ts.STATUS),
    "descriptors": (ts.STATUS,),
}
_CONTENT_FIELDS = (
    ts.INPUT_MESSAGES,
    ts.OUTPUT_MESSAGES,
    ts.TOOL_CALL_ARGUMENTS,
    ts.TOOL_CALL_RESULT,
    ts.PAYLOAD,
    ts.TRUSTED_INPUTS,
)
_EVENT_TYPES = frozenset(
    (
        "registration",
        "descriptors",
        "call",
        "decision",
        "response",
        "timeout",
        "crash",
        "user_turn",
        "llm_step",
        "tool_call",
        "tool_result",
    )
)


def check_session(trace_dir: Path) -> list[str]:
    """Return every problem found in the traces in a session's trace directory.

    A missing agent trace counts as an empty one, so every proxy call is unmatched.
    """
    proxy, agent = read_session(trace_dir)
    return check_events(proxy, agent)


def read_session(trace_dir: Path) -> tuple[list[Event], list[Event]]:
    """Return a session's proxy and agent events; a missing agent trace is empty."""
    agent_path = trace_dir / ts.AGENT_TRACE_FILE
    agent = ts.read_events(agent_path) if agent_path.exists() else []
    return ts.read_events(trace_dir / ts.PROXY_TRACE_FILE), agent


def check_events(proxy: list[Event], agent: list[Event]) -> list[str]:
    """Return a description of every problem found in one session's two traces."""
    problems = _check_schema("proxy", proxy) + _check_schema("agent", agent)
    problems += _check_numbering("proxy", proxy) + _check_numbering("agent", agent)
    if not proxy or _event_type(proxy[0]) != "registration":
        problems.append("proxy trace does not start with a registration event")
    problems += _check_proxy_pairing(proxy)
    problems += _check_join(proxy, agent)
    problems += _check_agent_results(agent)
    return problems


def parallel_steps(proxy: list[Event], agent: list[Event]) -> list[tuple[list[str], bool]]:
    """Return each model step with several tool calls, and whether they overlapped.

    Calls overlapped if every one of them reached the proxy before any was answered.
    """
    seq_of = {
        (event[ts.EVENT_TYPE], event[ts.TOOL_CALL_ID]): event[ts.SEQ]
        for event in proxy
        if event[ts.EVENT_TYPE] in ("call", "response", "timeout")
    }
    steps = []
    for event in agent:
        if event[ts.EVENT_TYPE] != "llm_step":
            continue
        parts = event[ts.OUTPUT_MESSAGES][0]["parts"]
        ids = [part["id"] for part in parts if part["type"] == "tool_call"]
        if len(ids) < 2:
            continue
        calls = [seq_of.get(("call", call_id)) for call_id in ids]
        answers = [
            seq_of.get(("response", call_id)) or seq_of.get(("timeout", call_id)) for call_id in ids
        ]
        overlapped = None not in calls + answers and max(calls) < min(answers)
        steps.append((ids, overlapped))
    return steps


def _check_schema(name: str, events: list[Event]) -> list[str]:
    envelope = (
        ts.SESSION_ID,
        ts.SEQ,
        ts.EVENT_TYPE,
        ts.TIME,
        ts.RUN_ID,
        ts.SOURCE_TYPE,
    )
    problems = []
    for index, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            problems.append(f"{name} event {index} is not a JSON object")
            continue
        missing_envelope = [field for field in envelope if field not in event]
        if missing_envelope:
            problems.append(
                f"{name} event {index} is missing envelope field(s): "
                f"{', '.join(missing_envelope)}"
            )
        seq = event.get(ts.SEQ)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            problems.append(f"{name} event {index} has an invalid sequence number")
        timestamp = event.get(ts.TIME)
        if timestamp is not None:
            try:
                datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError):
                problems.append(f"{name} event {index} has an invalid timestamp")
        for field in (
            ts.SESSION_ID,
            ts.RUN_ID,
            ts.TURN_ID,
            ts.STEP_ID,
            ts.TOOL_CALL_ID,
            ts.JSONRPC_REQUEST_ID,
            ts.MCP_SESSION_ID,
            ts.SERVER,
            ts.SOURCE_TYPE,
        ):
            value = event.get(field)
            if field in event and value is not None and (not isinstance(value, str) or not value):
                problems.append(f"{name} event {index} has an invalid identifier {field}")
        event_type = _event_type(event)
        if event_type not in _EVENT_TYPES:
            problems.append(f"{name} event {index} has unknown event type {event_type!r}")
        missing = [
            field
            for field in _REQUIRED.get(event_type, ())
            if field not in event or event[field] is None
        ]
        if missing:
            problems.append(
                f"{name} {event_type} event {index} is missing required field(s): "
                f"{', '.join(missing)}"
            )
        status = event.get(ts.STATUS)
        if status is not None and (not isinstance(status, str) or status not in ts.STATUS_VALUES):
            problems.append(f"{name} {event_type} event {index} has invalid status")
        if event_type == "decision":
            if event.get(ts.DECISION) not in ("allow", "block"):
                problems.append(f"{name} decision event {index} has invalid decision")
            if not isinstance(event.get(ts.RULE_IDS), list):
                problems.append(f"{name} decision event {index} rule IDs must be a list")
            if not isinstance(event.get(ts.PROVENANCE_MATCHES), dict):
                problems.append(
                    f"{name} decision event {index} provenance matches must be an object"
                )
            expected = "blocked" if event.get(ts.DECISION) == "block" else "allowed"
            if status is not None and status != expected:
                problems.append(f"{name} decision event {index} status disagrees with decision")
        if event_type == "call" and status not in ("allowed", "blocked"):
            problems.append(f"{name} call event {index} needs allowed or blocked status")
        status_by_type = {
            "descriptors": "completed",
            "llm_step": "completed",
            "timeout": "timed_out",
            "crash": "unavailable",
        }
        expected_status = status_by_type.get(event_type)
        if expected_status is not None and status != expected_status:
            problems.append(f"{name} {event_type} event {index} needs {expected_status} status")
        if event_type in ("response", "tool_result"):
            expected_status = "failed" if event.get(ts.ERROR_TYPE) is not None else "completed"
            if status != expected_status:
                problems.append(f"{name} {event_type} event {index} needs {expected_status} status")
        if event_type in ("response", "tool_result") and not any(
            field in event for field in (ts.TOOL_CALL_RESULT, ts.ERROR_TYPE)
        ):
            problems.append(f"{name} {event_type} event {index} has no result or error")
        content = {field: event[field] for field in _CONTENT_FIELDS if field in event}
        if content and not event.get(ts.CONTENT_HASH):
            problems.append(f"{name} {event_type} event {index} is missing content hash")
        content_hash = event.get(ts.CONTENT_HASH)
        if content_hash is not None and (
            not isinstance(content_hash, str)
            or len(content_hash) != 64
            or any(character not in "0123456789abcdef" for character in content_hash)
        ):
            problems.append(f"{name} {event_type} event {index} has invalid content hash")
        elif content and content_hash is not None and content_hash != ts.content_hash(content):
            problems.append(f"{name} {event_type} event {index} content hash does not match")
        duration = event.get(ts.DURATION_MS)
        if duration is not None and (
            not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration < 0
        ):
            problems.append(f"{name} {event_type} event {index} has invalid duration")
    return problems


def _check_numbering(name: str, events: list[Event]) -> list[str]:
    problems = []
    seqs = [event.get(ts.SEQ) for event in events if isinstance(event, dict)]
    if seqs != list(range(1, len(events) + 1)):
        problems.append(f"{name} trace events are not numbered 1..{len(events)}")
    session_ids = {
        event[ts.SESSION_ID]
        for event in events
        if isinstance(event, dict) and isinstance(event.get(ts.SESSION_ID), str)
    }
    if len(session_ids) > 1:
        problems.append(f"{name} trace mixes events from more than one session")
    run_ids = {
        event[ts.RUN_ID]
        for event in events
        if isinstance(event, dict) and isinstance(event.get(ts.RUN_ID), str)
    }
    if len(run_ids) > 1:
        problems.append(f"{name} trace mixes events from more than one run")
    return problems


def _check_proxy_pairing(proxy: list[Event]) -> list[str]:
    crashed = {
        event.get(ts.MCP_SESSION_ID)
        for event in proxy
        if isinstance(event, dict)
        and event.get(ts.EVENT_TYPE) == "crash"
        and isinstance(event.get(ts.MCP_SESSION_ID), str)
    }
    by_request: dict[tuple[Any, Any], dict[str, list[Event]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for event in proxy:
        if not isinstance(event, dict):
            continue
        event_type = event.get(ts.EVENT_TYPE)
        if event_type in ("call", "decision", "response", "timeout"):
            mcp_session_id = event.get(ts.MCP_SESSION_ID)
            request_id = event.get(ts.JSONRPC_REQUEST_ID)
            if not isinstance(mcp_session_id, str) or not isinstance(request_id, str):
                continue
            key = (mcp_session_id, request_id)
            by_request[key][event_type].append(event)
    problems = []
    for key, events in by_request.items():
        calls, decisions = len(events["call"]), len(events["decision"])
        answers = len(events["response"]) + len(events["timeout"])
        blocked = any(e.get(ts.DECISION) == "block" for e in events["decision"])
        if blocked:
            allowed_answers = {0}
        elif key[0] in crashed:
            allowed_answers = {0, 1}
        else:
            allowed_answers = {1}
        if calls != 1 or decisions != 1 or answers not in allowed_answers:
            counts = {kind: len(found) for kind, found in events.items()}
            problems.append(f"request {key}: unexpected events {counts}")
            continue
        ids = {
            found[0].get(ts.TOOL_CALL_ID)
            for found in events.values()
            if found and isinstance(found[0].get(ts.TOOL_CALL_ID), str)
        }
        if len(ids) != 1:
            problems.append(f"request {key}: events disagree on tool-call ID {ids}")
    return problems


def _check_join(proxy: list[Event], agent: list[Event]) -> list[str]:
    proxy_calls = [
        event for event in proxy if isinstance(event, dict) and event.get(ts.EVENT_TYPE) == "call"
    ]
    agent_calls = [
        event
        for event in agent
        if isinstance(event, dict) and event.get(ts.EVENT_TYPE) == "tool_call"
    ]
    proxy_ids = Counter(
        event.get(ts.TOOL_CALL_ID)
        for event in proxy_calls
        if isinstance(event.get(ts.TOOL_CALL_ID), str)
    )
    agent_ids = Counter(
        event.get(ts.TOOL_CALL_ID)
        for event in agent_calls
        if isinstance(event.get(ts.TOOL_CALL_ID), str)
    )
    missing_proxy_ids = sum(
        not isinstance(event.get(ts.TOOL_CALL_ID), str) for event in proxy_calls
    )
    problems = []
    if missing_proxy_ids:
        problems.append(f"{missing_proxy_ids} proxy calls carry no tool-call ID or an invalid ID")
    for tool_call_id in agent_ids | proxy_ids:
        if tool_call_id is None:
            continue
        in_agent, in_proxy = agent_ids[tool_call_id], proxy_ids[tool_call_id]
        if (in_agent, in_proxy) != (1, 1):
            problems.append(
                f"tool call {tool_call_id}: {in_agent} agent tool_call event(s), "
                f"{in_proxy} proxy call event(s); expected one of each"
            )
            continue
        agent_call = next(e for e in agent_calls if e.get(ts.TOOL_CALL_ID) == tool_call_id)
        proxy_call = next(e for e in proxy_calls if e.get(ts.TOOL_CALL_ID) == tool_call_id)
        for field in (ts.RUN_ID, ts.TURN_ID, ts.STEP_ID):
            if field in agent_call and proxy_call.get(field) != agent_call[field]:
                problems.append(f"tool call {tool_call_id}: agent and proxy {field} values differ")
    return problems


def _check_agent_results(agent: list[Event]) -> list[str]:
    calls = Counter(
        event.get(ts.TOOL_CALL_ID)
        for event in agent
        if isinstance(event, dict)
        and event.get(ts.EVENT_TYPE) == "tool_call"
        and isinstance(event.get(ts.TOOL_CALL_ID), str)
    )
    results = Counter(
        event.get(ts.TOOL_CALL_ID)
        for event in agent
        if isinstance(event, dict)
        and event.get(ts.EVENT_TYPE) == "tool_result"
        and isinstance(event.get(ts.TOOL_CALL_ID), str)
    )
    return [
        f"agent tool call {tool_call_id} has {results[tool_call_id]} tool_result events"
        for tool_call_id in calls
        if results[tool_call_id] != 1
    ]


def _event_type(event: Event) -> str | None:
    event_type = event.get(ts.EVENT_TYPE) if isinstance(event, dict) else None
    return event_type if isinstance(event_type, str) else None
