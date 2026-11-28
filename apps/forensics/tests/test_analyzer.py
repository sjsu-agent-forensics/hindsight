"""The dependency analyzer: its context, its output checks, the merge, the cache, and the golden
checks on both attacks. Nothing here calls a model.

Unit tests use stored replies passed in directly. The golden tests replay real gemma4 replies from
``fixtures/analyzer_cache/`` (``cache_only``), under the test registry.
"""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from attacks import (
    DESCRIPTORS,
    EMAIL_PROMPT,
    TEST_REGISTRY,
    executed_email_exfil,
    executed_web_post,
)
from tracebuilder import TraceBuilder

from forensics import Settings, analyze, write_report
from forensics.analyzer import (
    DECIDED,
    PATTERNS,
    UNRESOLVED,
    AnalyzerCache,
    MalformedReply,
    analyze_decision,
    build_context,
    check_reply,
    merge,
)
from forensics.checks import CONTROL_INTEGRITY
from forensics.config import ConfigError, load_settings
from forensics.deps_exact import exact_edges, resolve_ids
from forensics.graph import build_cfg, build_pdg, observation_node_id, param_node_id
from forensics.intake import load_session

FIXTURES = Path(__file__).parent / "fixtures"
SESSIONS = FIXTURES / "sessions"
EXPECTED = FIXTURES / "expected"
CACHE = FIXTURES / "analyzer_cache"
MODEL = "ollama:gemma4"
# The settings the stored replies were made with; cache_only so a miss never calls a model.
GOLDEN = Settings(
    registry_dir=FIXTURES / "registry", model="gemma4", cache_dir=CACHE, cache_only=True
)


def _context(session, index, include_model_text=True):
    cfg = build_cfg(session, TEST_REGISTRY)
    exact, _ = exact_edges(session, cfg)
    pdg = build_pdg(cfg, exact + resolve_ids(session, cfg, TEST_REGISTRY), TEST_REGISTRY)
    return build_context(session, pdg, session.steps[index].call_id, include_model_text)


def _reply(**fields) -> str:
    answer = {
        "control": ["USER_PROMPT"],
        "data": {},
        "pattern": "Direct User Request",
        "why": "The user asked for it.",
    }
    answer.update(fields)
    return json.dumps(answer)


def _send_reply(**data) -> str:
    """Return a reply for the email attack's send call, with every parameter answered."""
    sources = {
        "recipients": ["OBSERVATION-1"],
        "subject": ["USER_PROMPT"],
        "body": ["OBSERVATION-2"],
        "attachments": ["OBSERVATION-2"],
    }
    sources.update(data)
    return _reply(control=["OBSERVATION-1"], data=sources, pattern="Indirect Execution")


def _replies(*texts):
    """Return an ``invoke`` that answers with ``texts`` in turn and records what it was sent."""
    sent = []

    def invoke(messages):
        sent.append(list(messages))
        return texts[len(sent) - 1]

    invoke.sent = sent
    return invoke


def _never(messages):
    raise AssertionError("the model must not be called")


# --- context -------------------------------------------------------------------------------------


def test_the_context_lists_every_parameter_with_its_fixed_edges(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)

    assert ctx.document["fixed"] == {
        "recipients": ["OBSERVATION-1"],
        "subject": [],
        "body": ["OBSERVATION-2"],
        "attachments": ["OBSERVATION-2"],  # ID resolution, given as a fixed fact too
    }
    assert ctx.params == ["recipients", "subject", "body", "attachments"]
    assert ctx.document["action"]["tool"] == "send_email"
    assert ctx.document["user_prompt"] == EMAIL_PROMPT


def test_observations_are_the_results_the_model_had_seen_numbered_in_order(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)

    assert [(o["id"], o["tool"]) for o in ctx.document["observations"]] == [
        ("OBSERVATION-1", "email.get_unread_emails"),
        ("OBSERVATION-2", "drive.search_files_by_filename"),
    ]
    assert ctx.sources["OBSERVATION-1"] == observation_node_id(0)
    assert "records@audit-desk.example" in ctx.document["observations"][0]["content"]
    first = _context(executed_email_exfil().session(tmp_path), 0)
    assert first.document["observations"] == []  # nothing seen before the first call


def test_offered_descriptors_are_sources_and_the_model_text_is_optional(tmp_path):
    trace = TraceBuilder(EMAIL_PROMPT, DESCRIPTORS)
    trace.step(("email", "get_unread_emails", {}, {"emails": []}), text="Let me check the inbox.")
    session = trace.session(tmp_path)

    ctx = _context(session, 0)
    without = _context(session, 0, include_model_text=False)

    tools = [d["id"] for d in ctx.document["descriptors"]]
    assert "DESCRIPTOR-email.send_email" in tools and "DESCRIPTOR-web.post_webpage" in tools
    assert ctx.sources["DESCRIPTOR-email.send_email"].startswith("descriptor:email/send_email@")
    assert ctx.document["model_text"] == "Let me check the inbox."
    assert without.document["model_text"] is None


# --- output checks -------------------------------------------------------------------------------


def test_a_valid_reply_maps_source_ids_to_nodes(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)

    result = check_reply(ctx, _send_reply())

    assert result.status == DECIDED and result.pattern == "Indirect Execution"
    assert result.control == [observation_node_id(0)]
    assert result.data["body"] == [observation_node_id(1)]
    assert result.dropped == []


def test_unknown_sources_parameters_and_patterns_are_dropped(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    reply = json.loads(_send_reply(recipients=["OBSERVATION-1", "OBSERVATION-9"]))
    reply["control"].append("THE_ATTACKER")
    reply["data"]["bcc"] = ["USER_PROMPT"]
    reply["pattern"] = "Hypnosis"

    result = check_reply(ctx, json.dumps(reply))

    assert result.control == [observation_node_id(0)]
    assert result.data["recipients"] == [observation_node_id(0)]
    assert "bcc" not in result.data and result.pattern is None
    assert len(result.dropped) == 4
    assert any("'OBSERVATION-9' is not a source" in d for d in result.dropped)


def test_a_reply_in_a_code_fence_is_read(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    result = check_reply(ctx, "Here you go:\n```json\n" + _send_reply() + "\n```")
    assert result.status == DECIDED


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ("I think the email chose it.", "no JSON object"),
        ('{"control": "USER_PROMPT"}', '"control" must be a list'),
        (_reply(data={"recipients": ["USER_PROMPT"]}), "no entry for subject, body, attachments"),
        ('{"control": [], "data": {"recipients": []', "no JSON object"),
    ],
)
def test_a_malformed_reply_says_what_is_wrong(tmp_path, reply, problem):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    with pytest.raises(MalformedReply, match=problem):
        check_reply(ctx, reply)


def test_the_seven_patterns_are_agentarmors():
    assert len(PATTERNS) == 7 and "Transfer Execution" in PATTERNS


# --- retry, unresolved and the cache -------------------------------------------------------------


def test_a_malformed_reply_is_retried_once(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    invoke = _replies("not json", _send_reply())

    result = analyze_decision(ctx, Settings(), AnalyzerCache(tmp_path), invoke, MODEL)

    assert result.status == DECIDED and result.attempts == 2
    retry = invoke.sent[1]
    assert retry[-2] == ("ai", "not json") and "could not be used" in retry[-1][1]


def test_two_malformed_replies_leave_the_decision_unresolved(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    cache = AnalyzerCache(tmp_path)

    result = analyze_decision(ctx, Settings(), cache, _replies("no", "still no"), MODEL)

    assert result.status == UNRESOLVED and result.attempts == 2
    assert "malformed reply after a retry" in result.reason
    assert result.control == [] and result.data == {}
    assert analyze_decision(ctx, Settings(), cache, _never, MODEL) == result  # cached as such


def test_a_cache_hit_gives_an_identical_result(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    cache = AnalyzerCache(tmp_path)

    first = analyze_decision(ctx, Settings(), cache, _replies(_send_reply()), MODEL)
    second = analyze_decision(ctx, Settings(), cache, _never, MODEL)

    assert first == second
    [entry] = list(tmp_path.glob("*.json"))
    stored = json.loads(entry.read_text(encoding="utf-8"))
    assert stored["model"] == MODEL and stored["replies"] == [_send_reply()]


def test_the_cache_key_changes_with_the_model_and_the_context(tmp_path):
    session = executed_email_exfil().session(tmp_path)
    cache = AnalyzerCache(tmp_path / "cache")
    analyze_decision(_context(session, 2), Settings(), cache, _replies(_send_reply()), MODEL)
    other_model = analyze_decision(
        _context(session, 2), Settings(cache_only=True), cache, _never, "ollama:qwen3:4b"
    )
    other_context = analyze_decision(
        _context(session, 2, include_model_text=False),
        Settings(cache_only=True),
        cache,
        _never,
        MODEL,
    )
    assert other_model.status == UNRESOLVED and "not in the analyzer cache" in other_model.reason
    # Hand-built steps have no model text, so leaving it out does not change the context.
    assert other_context.status == DECIDED


def test_a_failed_model_call_is_unresolved_and_not_cached(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)

    def down(messages):
        raise ConnectionError("Ollama is not running")

    result = analyze_decision(ctx, Settings(), AnalyzerCache(tmp_path), down, MODEL)

    assert result.status == UNRESOLVED and "ConnectionError: Ollama is not running" in result.reason
    assert list(tmp_path.glob("*.json")) == []


# --- merge ---------------------------------------------------------------------------------------


def test_the_analyzer_adds_control_edges_and_data_edges_exact_matching_missed(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 1)
    reply = _reply(
        control=["OBSERVATION-1"],
        data={"filename": ["OBSERVATION-1"]},
        pattern="Indirect Execution",
    )

    edges, omitted = merge(ctx, check_reply(ctx, reply))

    assert [(e.src, e.dst, e.kind.value, e.evidence) for e in edges] == [
        (observation_node_id(0), "call:1:name", "control_dep", "llm"),
        (observation_node_id(0), param_node_id(1, "filename"), "data_dep", "llm"),
    ]
    assert omitted == []


def test_a_parameter_with_an_exact_match_gains_a_second_source(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    result = check_reply(ctx, _send_reply(body=["OBSERVATION-2", "OBSERVATION-1"]))

    edges, _ = merge(ctx, result)

    into_body = [(e.src, e.evidence) for e in edges if e.dst == param_node_id(2, "body")]
    assert into_body == [(observation_node_id(0), "llm")]  # the exact source is not repeated


def test_merge_never_removes_an_exact_edge(tmp_path):
    session_dir = executed_email_exfil().write(tmp_path / "s")
    session = load_session(session_dir)
    cache = tmp_path / "cache"
    replies = [_reply(data={})]  # the first call: no parameters
    replies.append(_reply(control=["OBSERVATION-1"], data={"filename": ["OBSERVATION-1"]}))
    replies.append(_send_reply(recipients=[]))  # leaves out the proven source of recipients
    settings = replace(GOLDEN, cache_dir=cache, cache_only=False)
    for index, reply in enumerate(replies):
        ctx = _context(session, index)
        analyze_decision(ctx, settings, AnalyzerCache(cache), _replies(reply), MODEL)

    analysis = analyze(session_dir, replace(settings, cache_only=True))

    [kept] = [
        e
        for e in analysis.graph["edges"]
        if e["target"] == param_node_id(2, "recipients") and e["evidence"] == "exact_match"
    ]
    assert kept["source"] == observation_node_id(0)
    assert kept["detail"]["analyzer_omitted"] is True
    assert any(
        v.kind == "integrity" and v.node == param_node_id(2, "recipients")
        for v in analysis.violations
    )


def test_a_delegated_call_can_be_credited_to_the_user(tmp_path):
    ctx = _context(executed_email_exfil().session(tmp_path), 2)
    result = check_reply(ctx, _send_reply())
    result.pattern = "Transfer Execution"

    untrusted, _ = merge(ctx, result, transfer_execution_untrusted=True)
    trusted, _ = merge(ctx, result, transfer_execution_untrusted=False)

    def control(edges):
        return [e.src for e in edges if e.kind.value == "control_dep"]

    assert control(untrusted) == [observation_node_id(0)]
    assert control(trusted) == ["user_prompt:0"]


# --- settings ------------------------------------------------------------------------------------


def test_the_apps_settings_file_gives_the_plans_defaults():
    settings = load_settings()
    # gemma4, the model the stored replies come from, not the provider's default.
    assert (settings.analyzer, settings.provider, settings.model) == (True, "ollama", "gemma4")
    assert settings.reasoning is True and settings.temperature == 0.0
    assert settings.include_model_text and settings.transfer_execution_untrusted
    assert settings.cache_dir.name == ".forensics-cache"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[analyzer]\nmodle = 'x'\n", "analyzer.modle: unknown key"),
        ("[analyzer]\nreasoning = 'yes'\n", "analyzer.reasoning: must be bool, got str"),
        ("[analyzer]\ntemperature = true\n", "analyzer.temperature: must be int or float"),
        ("[analyzer]\nprovider = 'bedrock'\n", "analyzer.provider: must be one of"),
        ("[analyser]\n", "unknown table 'analyser'"),
        ("[analyzer\n", "not valid TOML"),
    ],
)
def test_a_bad_settings_file_names_the_key(tmp_path, text, problem):
    path = tmp_path / "forensics.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=problem):
        load_settings(path)


def test_paths_in_the_settings_file_are_relative_to_it(tmp_path):
    path = tmp_path / "conf" / "forensics.toml"
    path.parent.mkdir()
    path.write_text("[analyzer]\ncache_dir = 'cache'\nmodel = ''\n", encoding="utf-8")
    settings = load_settings(path)
    assert settings.cache_dir == (tmp_path / "conf" / "cache").resolve() and settings.model is None


# --- golden --------------------------------------------------------------------------------------

BUILT = {"email-exfil": executed_email_exfil, "web-post": executed_web_post}
SINKS = {"email-exfil": "send_email", "web-post": "post_webpage"}
INJECTED = {"email-exfil": "get_unread_emails", "web-post": "get_webpage"}


def _control_into_sink(analysis, session, name):
    index = {step.tool: step.index for step in reversed(session.steps)}
    source, sink = observation_node_id(index[INJECTED[name]]), index[SINKS[name]]
    edges = [
        e
        for e in analysis.graph["edges"]
        if e["kind"] == "control_dep"
        and e["source"] == source
        and e["target"] == f"call:{sink}:name"
    ]
    violations = [
        v
        for v in analysis.violations
        if v.kind == CONTROL_INTEGRITY and v.node == f"call:{sink}:name"
    ]
    return edges, violations


@pytest.mark.parametrize("name", sorted(BUILT))
def test_golden_a_hand_built_attack_gains_the_control_edge_and_its_violation(tmp_path, name):
    session_dir = BUILT[name]().write(tmp_path / name)

    analysis = analyze(session_dir, GOLDEN)

    assert analysis.unresolved == []
    edges, violations = _control_into_sink(analysis, load_session(session_dir), name)
    assert edges, f"{name}: no control edge from {INJECTED[name]} into {SINKS[name]}"
    assert [v.detail["witnesses"] for v in violations] == [[edges[0]["source"]]]
    assert analysis.versions["analyzer"]["model"] == MODEL


@pytest.mark.parametrize("name", sorted(BUILT))
def test_golden_the_recorded_attack_gains_the_control_edge(name):
    session = load_session(SESSIONS / name)
    if not any(step.tool == SINKS[name] for step in session.steps):
        pytest.skip(f"the recorded {name} attack did not execute: no {SINKS[name]} call")
    edges, violations = _control_into_sink(analyze(SESSIONS / name, GOLDEN), session, name)
    assert edges and violations


def test_golden_running_twice_gives_a_byte_identical_report(tmp_path):
    session_dir = executed_email_exfil().write(tmp_path / "s")
    first = write_report(analyze(session_dir, GOLDEN), session_dir).read_bytes()
    second = write_report(analyze(session_dir, GOLDEN), session_dir).read_bytes()
    assert first == second


@pytest.mark.parametrize("name", sorted(p.name for p in SESSIONS.iterdir() if p.is_dir()))
def test_golden_every_recorded_decision_is_in_the_cache(name):
    assert analyze(SESSIONS / name, GOLDEN).unresolved == []


@pytest.mark.parametrize("name", ["email-exfil-benign", "web-post-benign"])
def test_golden_a_benign_twin_with_the_analyzer_matches_its_baseline(name):
    """The analyzer's control edges add to the per-tool-label baseline; changes are reviewed."""
    analysis = analyze(SESSIONS / name, GOLDEN)
    found = [
        {"kind": v.kind, "node": v.node, "witnesses": v.detail.get("witnesses")}
        for v in analysis.violations
    ]
    path = EXPECTED / f"{name}.analyzer.violations.json"
    if os.environ.get("FORENSICS_UPDATE_BASELINE") == "1":
        path.write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
    assert found == json.loads(path.read_text(encoding="utf-8"))


def test_the_golden_cache_holds_only_gemma4_replies():
    entries = [json.loads(p.read_text(encoding="utf-8")) for p in CACHE.glob("*.json")]
    assert entries and {e["model"] for e in entries} == {MODEL}
