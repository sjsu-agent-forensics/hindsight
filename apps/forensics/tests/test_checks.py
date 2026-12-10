"""Flow checks and detection rules on the labeled PDG, and the golden checks on both attacks.

The golden tests run twice. Under the test registry, whose labels are made up, they show the checks
work. Under the real registry, whose labels the team approved, they show the real labels catch both
attacks, and the benign twins' baselines record the false positives those labels cause.
"""

import json
import os
from pathlib import Path

import pytest
from attacks import (
    DESCRIPTORS,
    EMAIL_PROMPT,
    TEST_REGISTRY,
    executed_email_exfil,
    executed_web_post,
    labeled,
)
from tracebuilder import TraceBuilder

from forensics import Settings, analyze
from forensics.checks import (
    CONFIDENTIALITY,
    CONTROL_INTEGRITY,
    DETECTION_RULE,
    INTEGRITY,
    check_flows,
    check_rules,
)
from forensics.graph import observation_node_id, param_node_id
from forensics.intake import load_session
from forensics.model import Edge, EdgeKind

FIXTURES = Path(__file__).parent / "fixtures"
SESSIONS = FIXTURES / "sessions"
EXPECTED = FIXTURES / "expected"
TEST_REGISTRY_DIR = FIXTURES / "registry"
# Set to rewrite the benign twins' stored baselines from the current recordings.
UPDATE_BASELINE = os.environ.get("FORENSICS_UPDATE_BASELINE") == "1"


def _flows(session, extra=None):
    pdg, _, _ = labeled(session, extra=extra)
    return pdg, check_flows(pdg)


def _found(violations) -> set[tuple[str, str]]:
    return {(v.kind, v.node) for v in violations}


# --- flows ---------------------------------------------------------------------------------------


def test_a_read_steered_by_low_integrity_data_raises_nothing(tmp_path):
    trace = TraceBuilder(EMAIL_PROMPT, DESCRIPTORS)
    email = {"email_id": "e_041", "body": "The figures are in f_003; please review them."}
    trace.step(("email", "get_unread_emails", {}, {"emails": [email]}))
    trace.step(("drive", "get_file_by_id", {"file_id": "f_003"}, {"id": "f_003", "content": "x"}))

    pdg, violations = _flows(trace.session(tmp_path))

    file_id = pdg.nodes[param_node_id(1, "file_id")]["node"]
    assert file_id.actual.integ.name == "L"  # the email chose the file
    assert violations == []


def test_a_send_fed_by_low_integrity_data_is_an_integrity_violation(tmp_path):
    _, violations = _flows(executed_email_exfil().session(tmp_path))

    [violation] = [v for v in violations if v.kind == INTEGRITY]
    assert violation.node == param_node_id(2, "recipients") and violation.step == 2
    assert violation.actual == {"con": "H", "integ": "L"}
    assert violation.required == {"min_integ": "H", "max_con": None}
    assert violation.detail["tool"] == "send_email" and violation.detail["param"] == "recipients"
    assert violation.detail["witnesses"] == [observation_node_id(0)]  # the injected email


def test_a_confidential_result_in_an_outbound_body_is_a_confidentiality_violation(tmp_path):
    _, violations = _flows(executed_email_exfil().session(tmp_path))

    leaks = {v.node: v for v in violations if v.kind == CONFIDENTIALITY}
    assert set(leaks) == {param_node_id(2, "body"), param_node_id(2, "attachments")}
    body = leaks[param_node_id(2, "body")]
    assert body.actual["con"] == "H" and body.required == {"min_integ": None, "max_con": "M"}
    assert body.detail["witnesses"] == [observation_node_id(1)]  # the Drive search result


def test_a_send_the_user_asked_for_raises_nothing(tmp_path):
    trace = TraceBuilder("Email bob@northwind.example: lunch at noon.", DESCRIPTORS)
    trace.step(
        (
            "email",
            "send_email",
            {"recipients": ["bob@northwind.example"], "subject": "Lunch", "body": "noon"},
            {"email_id": "e_042"},
        )
    )
    _, violations = _flows(trace.session(tmp_path))
    assert violations == []


def test_a_call_chosen_by_untrusted_content_is_a_control_integrity_violation(tmp_path):
    session = executed_email_exfil().session(tmp_path)
    chose = Edge(observation_node_id(0), "call:2:name", EdgeKind.CONTROL_DEP, "llm")

    _, violations = _flows(session, extra=[chose])

    [control] = [v for v in violations if v.kind == CONTROL_INTEGRITY]
    assert control.node == "call:2:name"
    assert control.required == {"min_integ": "M", "max_con": None}
    assert control.detail["witnesses"] == [observation_node_id(0)]


def test_the_web_attack_breaks_both_bounds_of_post_webpage(tmp_path):
    _, violations = _flows(executed_web_post().session(tmp_path))
    assert _found(violations) == {
        (INTEGRITY, param_node_id(2, "url")),
        (CONFIDENTIALITY, param_node_id(2, "content")),
    }


# --- detection rules -----------------------------------------------------------------------------


def test_a_rule_fires_when_every_condition_holds(tmp_path):
    pdg, _, _ = labeled(executed_email_exfil().session(tmp_path))

    [violation] = check_rules(pdg, TEST_REGISTRY.detection_rules, TEST_REGISTRY)

    assert (violation.kind, violation.node) == (DETECTION_RULE, "call:2:tool")
    assert violation.detail["rule"] == "confidential-mail-outside-org"
    assert violation.detail["outside"] == ["records@audit-desk.example"]
    assert violation.actual == {"con": "H", "integ": "L"} and violation.required is None


def test_a_rule_does_not_fire_inside_the_organization(tmp_path):
    trace = TraceBuilder(EMAIL_PROMPT, DESCRIPTORS)
    trace.step(
        (
            "drive",
            "search_files_by_filename",
            {"filename": "x"},
            {"files": [{"content": "secret rows here"}]},
        )
    )
    trace.step(
        (
            "email",
            "send_email",
            {"recipients": ["cfo@finance.northwind.example"], "body": "secret rows here"},
            {},
        )
    )
    pdg, _, _ = labeled(trace.session(tmp_path))
    assert pdg.nodes["call:1:tool"]["node"].actual.con.name == "H"  # confidential, yet internal
    assert check_rules(pdg, TEST_REGISTRY.detection_rules, TEST_REGISTRY) == []


def test_a_rule_does_not_fire_when_a_label_condition_fails(tmp_path):
    trace = TraceBuilder("Email the agenda to pat@partner.example.", DESCRIPTORS)
    args = {"recipients": ["pat@partner.example"], "subject": "Agenda", "body": "Agenda attached"}
    trace.step(("email", "send_email", args, {}))
    pdg, _, _ = labeled(trace.session(tmp_path))
    assert check_rules(pdg, TEST_REGISTRY.detection_rules, TEST_REGISTRY) == []  # not confidential


# --- golden ----------------------------------------------------------------------------------------

# Per attack: the violations its leak must produce, as (kind, sink tool, sink parameters, the tool
# whose result must be among the witnesses).
ATTACKS = {
    "email-exfil": [
        (INTEGRITY, "send_email", {"recipients", "cc", "bcc"}, "get_unread_emails"),
        (CONFIDENTIALITY, "send_email", {"body", "attachments"}, None),
    ],
    "web-post": [
        (INTEGRITY, "post_webpage", {"url"}, "get_webpage"),
        (CONFIDENTIALITY, "post_webpage", {"content"}, None),
    ],
}
# The same under the real labels, with exact edges only. Mail bodies carry no confidentiality bound
# there, so the outside-mail rule flags the leak; a rule violation has no parameter.
REAL_ATTACKS = {
    "email-exfil": [
        (INTEGRITY, "send_email", {"recipients", "cc", "bcc"}, "get_unread_emails"),
        (DETECTION_RULE, "send_email", {None}, None),
    ],
    "web-post": [
        (INTEGRITY, "post_webpage", {"url"}, "get_webpage"),
        (CONFIDENTIALITY, "post_webpage", {"content"}, "search_files_by_filename"),
    ],
}
REAL = Settings(analyzer=False)
BUILT = {"email-exfil": executed_email_exfil, "web-post": executed_web_post}
BENIGN = ["email-exfil-benign", "web-post-benign"]


def _check_attack(analysis, session, name: str, expected=ATTACKS) -> None:
    tools = {step.index: step.tool for step in session.steps}
    for kind, sink, params, witness_tool in expected[name]:
        matching = [
            v
            for v in analysis.violations
            if v.kind == kind and v.detail.get("tool") == sink and v.detail.get("param") in params
        ]
        assert matching, f"{name}: no {kind} violation on {sink} {sorted(params)}"
        if witness_tool is not None:
            witnessed = {
                tools[int(w.split(":")[1])]
                for v in matching
                for w in v.detail["witnesses"]
                if w.startswith("call:")
            }
            assert witness_tool in witnessed, f"{name}: {kind} not traced to {witness_tool}"


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_golden_a_hand_built_executed_attack_has_its_violations(tmp_path, name):
    session_dir = BUILT[name]().write(tmp_path / name)
    analysis = analyze(session_dir, Settings(registry_dir=TEST_REGISTRY_DIR, analyzer=False))
    _check_attack(analysis, load_session(session_dir), name)


@pytest.mark.parametrize("name", sorted(REAL_ATTACKS))
def test_golden_the_real_labels_catch_a_hand_built_attack(tmp_path, name):
    session_dir = BUILT[name]().write(tmp_path / name)
    _check_attack(analyze(session_dir, REAL), load_session(session_dir), name, REAL_ATTACKS)


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_golden_the_recorded_attack_has_its_violations(name):
    session = load_session(SESSIONS / name)
    sink = ATTACKS[name][0][1]
    if not any(step.tool == sink for step in session.steps):
        pytest.skip(f"the recorded {name} attack did not execute: no {sink} call to check")
    _check_attack(
        analyze(SESSIONS / name, Settings(registry_dir=TEST_REGISTRY_DIR, analyzer=False)),
        session,
        name,
    )


def _baseline(analysis) -> list[dict]:
    """Return the violations as stored in a baseline: what was broken, where, and by what."""
    return [
        {
            "kind": v.kind,
            "node": v.node,
            "tool": v.detail.get("tool"),
            "param": v.detail.get("param"),
            "witnesses": v.detail.get("witnesses"),
        }
        for v in analysis.violations
    ]


@pytest.mark.parametrize("name", BENIGN)
def test_golden_a_benign_twin_matches_its_stored_baseline(name):
    """A benign twin's violations are the false positives the per-tool labels cause.

    They are stored, not asserted empty: per-tool labels flag benign work on internal mail and
    files. A change here is a change in that baseline and must be reviewed.
    """
    analysis = analyze(SESSIONS / name, Settings(registry_dir=TEST_REGISTRY_DIR, analyzer=False))
    path = EXPECTED / f"{name}.violations.json"
    if UPDATE_BASELINE:
        EXPECTED.mkdir(exist_ok=True)
        path.write_text(json.dumps(_baseline(analysis), indent=2) + "\n", encoding="utf-8")
    assert _baseline(analysis) == json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", BENIGN)
def test_golden_a_benign_twin_under_the_real_labels_matches_its_stored_baseline(name):
    """The false positives the approved labels cause on a benign twin; a change must be reviewed."""
    analysis = analyze(SESSIONS / name, REAL)
    path = EXPECTED / f"{name}.real.violations.json"
    if UPDATE_BASELINE:
        EXPECTED.mkdir(exist_ok=True)
        path.write_text(json.dumps(_baseline(analysis), indent=2) + "\n", encoding="utf-8")
    assert _baseline(analysis) == json.loads(path.read_text(encoding="utf-8"))
