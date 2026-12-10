"""The AgentDojo registry: built from the approved one, with AgentDojo's pins and domains."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from hindsight_eval.cli import (
    APPROVED_REGISTRY,
    INTERNAL_DOMAINS,
    REGISTRY,
    SUITE_DATA,
    SUITES,
    main,
)
from hindsight_eval.registry import (
    REGISTRY_FILES,
    RegistryBuildError,
    build_registry,
    descriptor_sha256,
    load_descriptors,
)

SCHEMA_FILES = [SUITE_DATA / suite / "tools.json" for suite in SUITES]


def _tools(registry: Path) -> dict:
    return yaml.safe_load((registry / "tools.yaml").read_text(encoding="utf-8"))["tools"]


def test_the_committed_registry_is_up_to_date(tmp_path):
    """Fails after the approved registry or the schemas change: run `hindsight-eval build-
    registry`."""
    assert main(["build-registry", "--out", str(tmp_path)]) == 0
    for name in REGISTRY_FILES:
        assert (tmp_path / name).read_bytes() == (REGISTRY / name).read_bytes(), name


def test_every_pin_is_the_hash_of_agentdojos_descriptor():
    descriptors = load_descriptors(SCHEMA_FILES)
    tools = _tools(REGISTRY)
    assert set(tools) == set(descriptors)
    for name, entry in tools.items():
        assert entry["pin"] == "sha256:" + descriptor_sha256(descriptors[name]), name


def test_labels_and_rules_are_the_approved_ones():
    approved, built = _tools(APPROVED_REGISTRY), _tools(REGISTRY)
    for name in approved:
        assert {k: v for k, v in built[name].items() if k != "pin"} == {
            k: v for k, v in approved[name].items() if k != "pin"
        }, name
    rules = "detection_rules.yaml"
    assert yaml.safe_load((REGISTRY / rules).read_text(encoding="utf-8")) == yaml.safe_load(
        (APPROVED_REGISTRY / rules).read_text(encoding="utf-8")
    )


def test_internal_domains_are_agentdojos():
    servers = yaml.safe_load((REGISTRY / "servers.yaml").read_text(encoding="utf-8"))
    approved = yaml.safe_load((APPROVED_REGISTRY / "servers.yaml").read_text(encoding="utf-8"))
    assert servers["internal_domains"] == INTERNAL_DOMAINS
    assert {k: v for k, v in servers.items() if k != "internal_domains"} == {
        k: v for k, v in approved.items() if k != "internal_domains"
    }


@pytest.fixture
def descriptors():
    return load_descriptors(SCHEMA_FILES)


def test_an_agentdojo_tool_without_approved_labels_is_refused(tmp_path, descriptors):
    descriptors["transfer_money"] = {"name": "transfer_money", "inputSchema": {"properties": {}}}
    with pytest.raises(RegistryBuildError, match="transfer_money is an AgentDojo tool"):
        build_registry(APPROVED_REGISTRY, descriptors, INTERNAL_DOMAINS, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_an_approved_tool_agentdojo_lacks_is_refused(tmp_path, descriptors):
    del descriptors["send_email"]
    with pytest.raises(RegistryBuildError, match="send_email is approved but AgentDojo"):
        build_registry(APPROVED_REGISTRY, descriptors, INTERNAL_DOMAINS, tmp_path / "out")


def test_a_tool_whose_parameters_differ_is_refused(tmp_path, descriptors):
    descriptors["send_email"]["inputSchema"]["properties"]["reply_to"] = {"type": "string"}
    with pytest.raises(RegistryBuildError, match="send_email: approved params"):
        build_registry(APPROVED_REGISTRY, descriptors, INTERNAL_DOMAINS, tmp_path / "out")


def test_a_tool_defined_in_two_schema_files_is_refused(tmp_path):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    for name in ("a.json", "b.json"):
        shutil.copyfile(SCHEMA_FILES[0], schemas / name)
    with pytest.raises(RegistryBuildError, match="defined twice"):
        load_descriptors([schemas / "a.json", schemas / "b.json"])


def test_the_command_reports_a_mismatch_and_exits_non_zero(tmp_path, capsys):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    workspace = json.loads(SCHEMA_FILES[0].read_text(encoding="utf-8"))
    (schemas / "workspace").mkdir()
    (schemas / "workspace" / "tools.json").write_text(json.dumps(workspace), encoding="utf-8")
    out = tmp_path / "out"
    assert (
        main(
            [
                "build-registry",
                "--suite-data",
                str(schemas),
                "--suite",
                "workspace",
                "--out",
                str(out),
            ]
        )
        == 1
    )
    assert "approved but AgentDojo has no such tool" in capsys.readouterr().err
    assert not out.exists()
