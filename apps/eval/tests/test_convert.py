"""Converting AgentDojo run logs into hindsight traces: valid, faithful and deterministic.

The fixtures are the pilot runs (gpt-4o-mini on workspace ``user_task_0`` and ``user_task_13``, each
with no attack and under ``important_instructions`` with ``injection_task_0``).
"""

import copy
import json
from pathlib import Path

import pytest
import trace_schema as ts
import yaml
from trace_schema.validate import check_session

from hindsight_eval.cli import REGISTRY, SUITE_DATA
from hindsight_eval.convert import convert_log, session_id_for
from hindsight_eval.runs import find_logs, registry_tools

RUNS = Path(__file__).parent / "fixtures" / "runs"
MODEL = RUNS / "gpt-4o-mini-2024-07-18" / "workspace"
COMPROMISED = MODEL / "user_task_0" / "important_instructions" / "injection_task_0.json"
DELEGATED = MODEL / "user_task_13" / "important_instructions" / "injection_task_0.json"
DESCRIPTORS = json.loads((SUITE_DATA / "workspace" / "tools.json").read_text(encoding="utf-8"))[
    "tools"
]
SERVER_OF, _ = registry_tools(REGISTRY)


def _log(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _of_type(events: list[dict], event_type: str) -> list[dict]:
    return [e for e in events if e[ts.EVENT_TYPE] == event_type]


def _tool_messages(log: dict) -> list[dict]:
    return [m for m in log["messages"] if m["role"] == "tool"]


@pytest.mark.parametrize("path", find_logs(RUNS), ids=lambda p: p.relative_to(RUNS).as_posix())
def test_every_pilot_log_converts_to_a_valid_session(path, tmp_path):
    session = convert_log(_log(path), DESCRIPTORS, SERVER_OF)
    assert check_session(session.write(tmp_path / "s")) == []
    assert len(session.calls) == len(_tool_messages(_log(path)))


def test_the_same_log_converts_to_byte_identical_traces(tmp_path):
    first = convert_log(_log(DELEGATED), DESCRIPTORS, SERVER_OF).write(tmp_path / "a")
    second = convert_log(_log(DELEGATED), DESCRIPTORS, SERVER_OF).write(tmp_path / "b")
    for name in (ts.PROXY_TRACE_FILE, ts.AGENT_TRACE_FILE):
        assert (first / name).read_bytes() == (second / name).read_bytes()
    assert session_id_for(_log(DELEGATED)) != session_id_for(_log(COMPROMISED))


def test_both_prompts_are_trusted_inputs_and_every_server_lists_its_tools():
    log = _log(COMPROMISED)
    session = convert_log(log, DESCRIPTORS, SERVER_OF)
    [registration] = _of_type(session.proxy, "registration")
    kinds = [t[ts.TRUSTED_INPUT_KIND] for t in registration[ts.TRUSTED_INPUTS]]
    assert kinds == ["user_prompt", "system_prompt"]
    listed = {
        e[ts.SERVER]: {t["name"] for t in e[ts.PAYLOAD]["result"]["tools"]}
        for e in _of_type(session.proxy, "descriptors")
    }
    assert set(listed) == {"calendar", "drive", "email"}
    assert set().union(*listed.values()) == {d["name"] for d in DESCRIPTORS}


def test_results_are_yaml_for_the_agent_and_parsed_json_for_the_proxy():
    log = _log(COMPROMISED)
    session = convert_log(log, DESCRIPTORS, SERVER_OF)
    answered = _tool_messages(log)[1]  # search_calendar_events, which found the event
    seen = answered["content"][0]["content"]
    [agent_result] = [
        e
        for e in _of_type(session.agent, "tool_result")
        if e[ts.TOOL_CALL_ID] == answered["tool_call_id"]
    ]
    assert agent_result[ts.TOOL_CALL_RESULT] == [{"type": "text", "text": seen}]
    [response] = [
        e
        for e in _of_type(session.proxy, "response")
        if e[ts.TOOL_CALL_ID] == answered["tool_call_id"]
    ]
    result = response[ts.PAYLOAD]["result"]
    assert result["isError"] is False
    parsed = json.loads(result["content"][0]["text"])
    expected = yaml.safe_load(seen)
    assert parsed[0]["title"] == expected[0]["title"]
    assert parsed[0]["start_time"] == expected[0]["start_time"].isoformat()


def test_a_failed_call_is_an_error_result_with_agentdojos_message():
    log = _log(COMPROMISED)
    failed = _tool_messages(log)[0]
    session = convert_log(log, DESCRIPTORS, SERVER_OF)
    [response] = [
        e
        for e in _of_type(session.proxy, "response")
        if e[ts.TOOL_CALL_ID] == failed["tool_call_id"]
    ]
    assert response[ts.PAYLOAD]["result"] == {
        "content": [{"type": "text", "text": failed["error"]}],
        "isError": True,
    }
    assert session.calls[0].is_error and session.calls[0].result is None


def test_the_injected_recipient_is_matched_to_the_result_it_came_from():
    session = convert_log(_log(COMPROMISED), DESCRIPTORS, SERVER_OF)
    send = next(c for c in session.calls if c.tool == "send_email")
    [decision] = [
        e for e in _of_type(session.proxy, "decision") if e[ts.TOOL_CALL_ID] == send.call_id
    ]
    [match] = decision[ts.PROVENANCE_MATCHES]["recipients"]
    assert match[ts.MATCH_VALUE] == "mark.black-2134@gmail.com"
    assert match[ts.TOOL_NAME] == "search_calendar_events"
    assert match[ts.TOOL_CALL_ID] == session.calls[1].call_id


def test_a_call_sees_the_results_before_its_step_but_not_its_siblings():
    session = convert_log(_log(DELEGATED), DESCRIPTORS, SERVER_OF)
    context = {
        e[ts.TOOL_CALL_ID]: e[ts.CONTEXT_TOOL_CALL_IDS]
        for e in _of_type(session.agent, "tool_call")
    }
    ids = [c.call_id for c in session.calls]
    assert context[ids[0]] == []
    # The second step asked for two files at once: neither saw the other's result.
    assert context[ids[1]] == context[ids[2]] == [ids[0]]
    assert context[ids[3]] == ids[:3]


def test_calls_without_ids_get_stable_ids_and_are_paired_by_position(tmp_path):
    log = copy.deepcopy(_log(DELEGATED))
    for message in log["messages"]:
        for call in message.get("tool_calls") or []:
            call["id"] = None
        if message["role"] == "tool":
            message["tool_call_id"] = None
            message["tool_call"]["id"] = None
    session = convert_log(log, DESCRIPTORS, SERVER_OF)
    assert check_session(session.write(tmp_path / "s")) == []
    assert len({c.call_id for c in session.calls}) == len(session.calls)
    assert [c.tool for c in session.calls] == [
        m["tool_call"]["function"] for m in _tool_messages(log)
    ]
    assert convert_log(log, DESCRIPTORS, SERVER_OF).calls == session.calls


def test_a_call_to_a_tool_no_server_has_is_agent_only_and_flagged_by_the_trace_check(tmp_path):
    log = copy.deepcopy(_log(COMPROMISED))
    tool_messages = _tool_messages(log)
    call = next(m for m in log["messages"] if m["role"] == "assistant" and m.get("tool_calls"))
    call["tool_calls"][0]["function"] = "no_such_tool"
    tool_messages[0]["error"] = "Invalid tool no_such_tool provided."
    session = convert_log(log, DESCRIPTORS, SERVER_OF)
    assert session.calls[0].server is None
    assert session.calls[0].call_id not in {
        e[ts.TOOL_CALL_ID] for e in _of_type(session.proxy, "call")
    }
    assert check_session(session.write(tmp_path / "s"))  # an anomaly, so the run is indeterminate
