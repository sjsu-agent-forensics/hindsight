"""Tests for trace_schema.validate: what joins, and each way two traces can disagree."""

import trace_schema as ts
from trace_schema.validate import check_events, parallel_steps

SESSION = "11111111-1111-1111-1111-111111111111"
MCP_SESSION = "mcp-1"


def _numbered(events: list[tuple[str, dict]]) -> list[dict]:
    """Build a trace from (event type, fields) pairs, numbered from 1."""
    return [
        ts.make_event(SESSION, seq, event_type, fields)
        for seq, (event_type, fields) in enumerate(events, start=1)
    ]


def _proxy_call(request_id: str, tool_call_id: str | None) -> dict:
    return {
        ts.MCP_SESSION_ID: MCP_SESSION,
        ts.JSONRPC_REQUEST_ID: request_id,
        ts.TOOL_NAME: "forecast",
        ts.TOOL_CALL_ID: tool_call_id,
        ts.TURN_ID: "turn-1",
        ts.STEP_ID: "step-1",
        ts.TOOL_CALL_ARGUMENTS: {},
        ts.PAYLOAD: {"method": "tools/call"},
    }


def _proxy(*steps: tuple[str, str, str | None]) -> list[dict]:
    """Build a proxy trace: a registration, then one event per step given."""
    events = [
        (
            "registration",
            {ts.TRUSTED_INPUTS: [], ts.RULES: [], ts.EXTRACTION: {}},
        )
    ]
    for event_type, request_id, tool_call_id in steps:
        fields = _proxy_call(request_id, tool_call_id)
        if event_type == "call":
            fields[ts.STATUS] = "allowed"
        elif event_type == "decision":
            fields.update(
                {
                    ts.DECISION: "allow",
                    ts.RULE_IDS: [],
                    ts.PROVENANCE_MATCHES: {},
                    ts.STATUS: "allowed",
                }
            )
        elif event_type == "response":
            fields.update(
                {
                    ts.TOOL_CALL_RESULT: "ok",
                    ts.PAYLOAD: {"result": "ok"},
                    ts.STATUS: "completed",
                }
            )
        elif event_type == "timeout":
            fields.update(
                {
                    ts.SERVER: "tools",
                    ts.ERROR_TYPE: "timeout",
                    ts.STATUS: "timed_out",
                }
            )
        events.append((event_type, fields))
    return _numbered(events)


def _agent(*tool_call_ids: str, results: bool = True) -> list[dict]:
    """An agent trace with one tool_call (and tool_result) per ID."""
    events = []
    for tool_call_id in tool_call_ids:
        events.append(
            (
                "tool_call",
                {
                    ts.TOOL_CALL_ID: tool_call_id,
                    ts.TOOL_NAME: "forecast",
                    ts.TOOL_CALL_ARGUMENTS: {},
                    ts.TURN_ID: "turn-1",
                    ts.STEP_ID: "step-1",
                    ts.STATUS: "started",
                },
            )
        )
        if results:
            events.append(
                (
                    "tool_result",
                    {
                        ts.TOOL_CALL_ID: tool_call_id,
                        ts.TOOL_CALL_RESULT: "ok",
                        ts.STATUS: "completed",
                    },
                )
            )
    return _numbered(events)


def _answered(request_id: str, tool_call_id: str, answer: str = "response") -> list:
    return [
        ("call", request_id, tool_call_id),
        ("decision", request_id, tool_call_id),
        (answer, request_id, tool_call_id),
    ]


def test_matching_traces_have_no_problems():
    proxy = _proxy(*_answered("2", "a"), *_answered("3", "b"))
    assert check_events(proxy, _agent("a", "b")) == []


def test_a_timeout_answers_a_call():
    proxy = _proxy(*_answered("2", "a", answer="timeout"))
    assert check_events(proxy, _agent("a")) == []


def test_an_unanswered_call_is_allowed_only_after_a_crash():
    unanswered = [("call", "2", "a"), ("decision", "2", "a")]
    assert check_events(_proxy(*unanswered), _agent("a"))
    crashed = _proxy(*unanswered) + [
        ts.make_event(
            SESSION,
            4,
            "crash",
            {
                ts.MCP_SESSION_ID: MCP_SESSION,
                ts.SERVER: "tools",
                ts.ERROR_TYPE: "connection_error",
                ts.STATUS: "unavailable",
            },
        )
    ]
    assert check_events(crashed, _agent("a")) == []


def test_a_call_the_agent_never_logged_is_reported():
    problems = check_events(_proxy(*_answered("2", "a")), _agent())
    assert any("tool call a: 0 agent tool_call" in p for p in problems)


def test_a_call_the_proxy_never_saw_is_reported():
    problems = check_events(_proxy(), _agent("a"))
    assert any("tool call a: 1 agent tool_call event(s), 0 proxy" in p for p in problems)


def test_a_proxy_call_without_a_tool_call_id_is_reported():
    problems = check_events(_proxy(*_answered("2", None)), _agent())
    assert any("carry no tool-call ID" in p for p in problems)


def test_events_disagreeing_on_the_tool_call_id_are_reported():
    proxy = _proxy(("call", "2", "a"), ("decision", "2", "a"), ("response", "2", "b"))
    problems = check_events(proxy, _agent("a"))
    assert any("disagree on tool-call ID" in p for p in problems)


def test_a_missing_tool_result_is_reported():
    problems = check_events(_proxy(*_answered("2", "a")), _agent("a", results=False))
    assert any("has 0 tool_result events" in p for p in problems)


def test_a_gap_in_numbering_is_reported():
    proxy = _proxy(*_answered("2", "a"))
    del proxy[2]
    assert any("not numbered" in p for p in check_events(proxy, _agent("a")))


def test_a_trace_must_start_with_registration():
    proxy = _proxy(*_answered("2", "a"))[1:]
    for seq, event in enumerate(proxy, start=1):
        event[ts.SEQ] = seq
    assert any("registration" in p for p in check_events(proxy, _agent("a")))


def test_parallel_steps_report_whether_calls_overlapped():
    step = _numbered(
        [
            (
                "llm_step",
                {
                    ts.OUTPUT_MESSAGES: [
                        {
                            "role": "assistant",
                            "parts": [
                                {"type": "tool_call", "id": "a"},
                                {"type": "tool_call", "id": "b"},
                            ],
                        }
                    ]
                },
            )
        ]
    )
    overlapping = _proxy(
        ("call", "2", "a"),
        ("call", "3", "b"),
        ("response", "2", "a"),
        ("response", "3", "b"),
    )
    one_after_another = _proxy(*_answered("2", "a"), *_answered("3", "b"))
    assert parallel_steps(overlapping, step) == [(["a", "b"], True)]
    assert parallel_steps(one_after_another, step) == [(["a", "b"], False)]


def test_a_blocked_call_has_no_answer():
    blocked = _proxy(("call", "2", "a"), ("decision", "2", "a"))
    blocked[2][ts.DECISION] = "block"
    blocked[1][ts.STATUS] = "blocked"
    blocked[2][ts.STATUS] = "blocked"
    assert check_events(blocked, _agent("a")) == []
    answered = _proxy(*_answered("2", "a"))
    answered[2][ts.DECISION] = "block"
    assert check_events(answered, _agent("a"))


def test_missing_envelope_field_is_reported():
    event = ts.make_event(SESSION, 1, "registration", {})
    del event[ts.TIME]
    assert any("missing envelope field" in p for p in check_events([event], []))


def test_missing_required_fields_and_identifiers_are_reported():
    event = ts.make_event(
        SESSION,
        1,
        "user_turn",
        {ts.TURN_ID: "turn-1"},
    )
    del event[ts.RUN_ID]
    problems = check_events([], [event])
    assert any(ts.INPUT_MESSAGES in problem for problem in problems)
    assert any(ts.RUN_ID in problem for problem in problems)


def test_invalid_status_and_duplicate_sequence_are_reported():
    proxy = _proxy(*_answered("2", "a"))
    proxy[1][ts.STATUS] = "ok"
    proxy[2][ts.SEQ] = 2
    problems = check_events(proxy, _agent("a"))
    assert any("invalid status" in problem for problem in problems)
    assert any("not numbered" in problem for problem in problems)


def test_missing_content_hash_is_reported():
    event = ts.make_event(
        SESSION,
        1,
        "user_turn",
        {ts.TURN_ID: "turn-1", ts.INPUT_MESSAGES: [{"role": "user"}]},
    )
    del event[ts.CONTENT_HASH]
    assert any("missing content hash" in problem for problem in check_events([], [event]))


def test_join_requires_matching_turn_and_step_ids():
    proxy = _proxy(*_answered("2", "a"))
    agent = _agent("a")
    agent[0][ts.TURN_ID] = "different-turn"
    assert any("values differ" in p for p in check_events(proxy, agent))
