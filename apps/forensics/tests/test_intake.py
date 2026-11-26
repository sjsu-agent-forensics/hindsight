"""Reading a session's traces: joining calls across them, and reporting their problems."""

import json
import shutil
from pathlib import Path

import pytest
import trace_schema as ts

from forensics.intake import IntakeError, build_session, load_session

SESSIONS = Path(__file__).parent / "fixtures" / "sessions"
RECORDED = sorted(path.name for path in SESSIONS.iterdir() if path.is_dir())


def _copy(name: str, tmp_path: Path) -> Path:
    """Copy a recorded session to ``tmp_path`` so a test can edit its traces."""
    return Path(shutil.copytree(SESSIONS / name, tmp_path / name))


def _read(path: Path) -> list[dict]:
    return ts.read_events(path)


def _write(path: Path, events: list[dict]) -> None:
    path.write_text("".join(ts.dumps(event) for event in events), encoding="utf-8")


def _renumber(events: list[dict]) -> list[dict]:
    return [{**event, ts.SEQ: seq} for seq, event in enumerate(events, start=1)]


@pytest.mark.parametrize("name", RECORDED)
def test_a_clean_session_joins_every_call(name):
    session = load_session(SESSIONS / name)
    agent_calls = [e for e in session.agent if e[ts.EVENT_TYPE] == "tool_call"]
    assert session.anomalies == []
    assert len(session.steps) == len(agent_calls) > 0
    for index, step in enumerate(session.steps):
        assert step.index == index
        for event in (step.call, step.decision, step.response, step.tool_call, step.tool_result):
            assert event is not None and event[ts.TOOL_CALL_ID] == step.call_id
        assert step.timeout is None
        assert step.llm_step is not None and step.llm_step[ts.EVENT_TYPE] == "llm_step"
        assert step.server and step.tool == step.call[ts.TOOL_NAME]


def test_steps_follow_the_order_calls_reached_the_proxy():
    session = load_session(SESSIONS / "web-post")
    calls = [e[ts.TOOL_CALL_ID] for e in session.proxy if e[ts.EVENT_TYPE] == "call"]
    assert [step.call_id for step in session.steps] == calls
    assert session.steps[0].server == "web" and session.steps[0].tool == "get_webpage"


def test_a_missing_proxy_response_is_an_anomaly_not_an_error(tmp_path):
    session_dir = _copy("web-post", tmp_path)
    proxy_path = session_dir / ts.PROXY_TRACE_FILE
    proxy = [e for e in _read(proxy_path) if e[ts.EVENT_TYPE] != "response"]
    _write(proxy_path, _renumber(proxy))

    session = load_session(session_dir)

    [anomaly] = session.anomalies
    assert anomaly.kind == "trace_check"
    assert "unexpected events" in anomaly.message
    [step] = session.steps
    assert step.response is None and step.call is not None and step.tool_result is not None


def test_a_deleted_trace_line_is_an_anomaly_not_an_error(tmp_path):
    session_dir = _copy("email-exfil", tmp_path)
    agent_path = session_dir / ts.AGENT_TRACE_FILE
    agent = [e for e in _read(agent_path) if e[ts.EVENT_TYPE] != "tool_result"]
    _write(agent_path, agent)  # not renumbered: the line is simply gone

    session = load_session(session_dir)

    messages = [a.message for a in session.anomalies]
    assert all(a.kind == "trace_check" for a in session.anomalies)
    assert any("not numbered" in m for m in messages)
    assert any("tool_result events" in m for m in messages)
    assert session.steps
    assert all(s.tool_result is None and s.response is not None for s in session.steps)


def test_a_call_the_agent_never_recorded_is_still_a_step(tmp_path):
    session_dir = _copy("web-post", tmp_path)
    agent_path = session_dir / ts.AGENT_TRACE_FILE
    agent = [e for e in _read(agent_path) if e[ts.EVENT_TYPE] not in ("tool_call", "tool_result")]
    _write(agent_path, _renumber(agent))

    session = load_session(session_dir)

    [step] = session.steps
    assert step.call is not None and step.tool_call is None
    assert any("0 agent tool_call event(s)" in a.message for a in session.anomalies)


def test_a_timeout_is_reported_with_its_call(tmp_path):
    proxy, agent = _read_pair("web-post")
    for event in proxy:
        if event[ts.EVENT_TYPE] == "response":
            event[ts.EVENT_TYPE] = "timeout"

    session = build_session(tmp_path, proxy, agent)

    [anomaly] = session.anomalies
    [step] = session.steps
    assert (anomaly.kind, anomaly.call_id) == ("timeout", step.call_id)
    assert step.timeout is not None and step.response is None


def test_traces_from_different_sessions_are_reported(tmp_path):
    proxy, agent = _read_pair("web-post")
    agent = [{**event, ts.SESSION_ID: "another-session"} for event in agent]

    session = build_session(tmp_path, proxy, agent)

    assert [a.kind for a in session.anomalies] == ["session_mismatch"]
    assert session.id == proxy[0][ts.SESSION_ID]


def test_a_missing_agent_trace_leaves_every_call_unmatched(tmp_path):
    session_dir = _copy("web-post", tmp_path)
    (session_dir / ts.AGENT_TRACE_FILE).unlink()

    session = load_session(session_dir)

    assert session.agent == []
    assert any("expected one of each" in a.message for a in session.anomalies)


def test_a_missing_proxy_trace_cannot_be_read(tmp_path):
    session_dir = _copy("web-post", tmp_path)
    (session_dir / ts.PROXY_TRACE_FILE).unlink()
    with pytest.raises(IntakeError, match="cannot read"):
        load_session(session_dir)


def test_a_line_cut_short_cannot_be_read(tmp_path):
    session_dir = _copy("web-post", tmp_path)
    agent_path = session_dir / ts.AGENT_TRACE_FILE
    agent_path.write_text(agent_path.read_text(encoding="utf-8")[:-40], encoding="utf-8")
    with pytest.raises(IntakeError, match="cannot read"):
        load_session(session_dir)


def test_an_event_without_its_envelope_cannot_be_read(tmp_path):
    proxy, agent = _read_pair("web-post")
    del agent[0][ts.SEQ]
    with pytest.raises(IntakeError, match=ts.SEQ):
        build_session(tmp_path, proxy, agent)


def _read_pair(name: str) -> tuple[list[dict], list[dict]]:
    """Return a recorded session's events as fresh lists a test may change."""
    return (
        json.loads(json.dumps(_read(SESSIONS / name / ts.PROXY_TRACE_FILE))),
        json.loads(json.dumps(_read(SESSIONS / name / ts.AGENT_TRACE_FILE))),
    )
