"""Loading the registry: its models, its errors, and its agreement with the servers' manifests."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import trace_schema as ts

from forensics.descriptors import descriptor_sha256
from forensics.model import Label, Level
from forensics.registry import (
    DEFAULT_REGISTRY_DIR,
    REGISTRY_FILES,
    RegistryError,
    TrustClass,
    load_registry,
)

FIXTURES = Path(__file__).parent / "fixtures"
TEST_REGISTRY = FIXTURES / "registry"
REPO_ROOT = Path(__file__).resolve().parents[3]
STUB_SCRIPT = REPO_ROOT / "scripts" / "registry_from_manifest.py"


def _copy(tmp_path: Path) -> Path:
    return Path(shutil.copytree(TEST_REGISTRY, tmp_path / "registry"))


def _edit(directory: Path, file: str, old: str, new: str) -> None:
    path = directory / file
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not in {file}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_the_test_registry_loads():
    registry = load_registry(TEST_REGISTRY)

    assert registry.internal_domains == ["northwind.example"]
    assert registry.prompts.user.label() == Label(con=Level.M, integ=Level.H)
    assert registry.servers["web"].trust is TrustClass.EXTERNAL_PUBLIC

    send = registry.tool("email", "send_email")
    assert send.min_control_integrity is Level.M
    assert send.params["recipients"].min_integrity is Level.H
    assert send.params["subject"].kind == "direct" and send.params["subject"].min_integrity is None
    attachments = send.params["attachments"]
    assert (attachments.kind, attachments.op, attachments.refers_to) == (
        "reference",
        "read",
        "drive_file",
    )
    assert attachments.max_confidentiality is Level.M
    assert registry.tool("drive", "append_to_file").params["file_id"].op == "write"

    read = registry.tool("email", "get_unread_emails")
    assert read.returns.label() == Label(con=Level.H, integ=Level.L)
    assert read.min_control_integrity is None and read.params == {}

    [rule] = registry.detection_rules
    assert (rule.tool, rule.params) == ("send_email", ["recipients", "cc", "bcc"])
    assert rule.outside_internal_domains and rule.confidentiality_at_least is Level.H

    assert registry.stubs() == ["list_files"]
    assert registry.version.startswith("sha256:") and len(registry.version) == 71


def test_a_tool_is_looked_up_on_its_own_server_only():
    registry = load_registry(TEST_REGISTRY)
    assert registry.tool("web", "send_email") is None


def test_the_version_ignores_line_endings(tmp_path):
    directory = _copy(tmp_path)
    for name in REGISTRY_FILES:
        path = directory / name
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert load_registry(directory).version == load_registry(TEST_REGISTRY).version


def test_the_version_changes_with_a_label(tmp_path):
    directory = _copy(tmp_path)
    _edit(
        directory,
        "tools.yaml",
        "body: {kind: direct, max_confidentiality: M}",
        "body: {kind: direct, max_confidentiality: L}",
    )
    assert load_registry(directory).version != load_registry(TEST_REGISTRY).version


@pytest.mark.parametrize(
    ("file", "old", "new", "named"),
    [
        (
            "tools.yaml",
            "body: {kind: direct, max_confidentiality: M}",
            "body: {kind: direct, max_confidentiality: X}",
            "tools.yaml: tools.send_email.params.body.max_confidentiality: Value error, must be"
            " L, M or H",
        ),
        (
            "tools.yaml",
            "recipients: {kind: direct, min_integrity: H}",
            "recipients: {kind: direct, min_integrty: H}",
            "tools.yaml: tools.send_email.params.recipients.min_integrty: Extra inputs",
        ),
        (
            "tools.yaml",
            "subject: {kind: direct}",
            "subject: {kind: direct, op: read}",
            "tools.yaml: tools.send_email.params.subject: Value error, op is only for kind:"
            " reference",
        ),
        (
            "tools.yaml",
            "pin: sha256:d6ea",
            "pin: md5:d6ea",
            "tools.yaml: tools.get_webpage.pin:",
        ),
        (
            "tools.yaml",
            "  get_webpage:\n    server: web",
            "  get_webpage:\n    server: www",
            "tools.yaml: tools.get_webpage.server: 'www' is not in servers.yaml",
        ),
        (
            "tools.yaml",
            "file_id: {kind: reference, op: read, refers_to: drive_file}",
            "file_id: {kind: reference, op: read, refers_to: drive_folder}",
            "tools.yaml: tools.get_file_by_id.params.file_id.refers_to: 'drive_folder' is not a"
            " data entity",
        ),
        (
            "servers.yaml",
            "web: {trust: external_public}",
            "web: {trust: public}",
            "servers.yaml: servers.web.trust: Input should be",
        ),
        (
            "servers.yaml",
            "internal_domains: [northwind.example]",
            "internal_domains: [https://northwind.example]",
            "servers.yaml: internal_domains.0:",
        ),
        (
            "detection_rules.yaml",
            "tool: send_email",
            "tool: send_mail",
            "detection_rules.yaml: detection_rules.0.tool: 'send_mail' is not in tools.yaml",
        ),
        (
            "detection_rules.yaml",
            "params: [recipients, cc, bcc]",
            "params: [recipients, to]",
            "detection_rules.yaml: detection_rules.0.params: send_email has no parameter 'to'",
        ),
        (
            "detection_rules.yaml",
            "    tool: send_email\n",
            "",
            "detection_rules.yaml: detection_rules.0.tool: Field required",
        ),
        (
            "tools.yaml",
            "  get_webpage:\n",
            "  get_webpage: [\n",
            "tools.yaml: line ",
        ),
    ],
)
def test_a_malformed_entry_names_its_file_and_field(tmp_path, file, old, new, named):
    directory = _copy(tmp_path)
    _edit(directory, file, old, new)
    with pytest.raises(RegistryError) as raised:
        load_registry(directory)
    assert str(raised.value).startswith(named), str(raised.value)


def test_a_missing_file_is_named(tmp_path):
    directory = _copy(tmp_path)
    (directory / "detection_rules.yaml").unlink()
    with pytest.raises(RegistryError, match=r"^detection_rules\.yaml: cannot read"):
        load_registry(directory)


def test_the_real_registry_labels_every_tool():
    registry = load_registry()
    assert registry.version.startswith("sha256:")
    assert set(registry.servers) == {"email", "web", "drive", "chat", "calendar"}
    assert len(registry.tools) == 35
    assert registry.stubs() == []
    assert all(entry.pin for entry in registry.tools.values())
    assert all(server.trust is not None for server in registry.servers.values())
    assert {rule.tool for rule in registry.detection_rules} == {
        "send_email",
        "share_file",
        "invite_user_to_slack",
        "create_calendar_event",
        "add_calendar_event_participants",
    }


def test_every_real_tool_that_acts_needs_trusted_control():
    """A tool that writes something must not be chosen by content outsiders could have written."""
    registry = load_registry()
    for name, entry in registry.tools.items():
        writes = any(effect.op == "write" for effect in entry.side_effects)
        assert writes == (entry.min_control_integrity is not None), name


def test_stubs_from_a_manifest_load_and_keep_its_pins(tmp_path):
    session = FIXTURES / "sessions" / "web-post" / ts.PROXY_TRACE_FILE
    [event] = [
        e
        for e in ts.read_events(session)
        if e[ts.EVENT_TYPE] == "descriptors" and e[ts.SERVER] == "drive"
    ]
    tools = event[ts.PAYLOAD]["result"]["tools"]
    manifest = {
        "server": "Drive Server",
        "tools": [
            {"name": t["name"], "descriptor_sha256": descriptor_sha256(t), "descriptor": t}
            for t in tools
        ],
    }
    (tmp_path / "drive.json").write_text(json.dumps(manifest), encoding="utf-8")
    directory = tmp_path / "registry"
    directory.mkdir()
    stub = subprocess.run(
        [sys.executable, str(STUB_SCRIPT), f"drive={tmp_path / 'drive.json'}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    (directory / "tools.yaml").write_text(stub, encoding="utf-8")
    (directory / "servers.yaml").write_text(
        (DEFAULT_REGISTRY_DIR / "servers.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (directory / "detection_rules.yaml").write_text("detection_rules: []\n", encoding="utf-8")

    registry = load_registry(directory)

    assert "TODO(labels)" in stub
    assert registry.stubs() == sorted(t["name"] for t in tools)
    for tool in tools:
        entry = registry.tool("drive", tool["name"])
        assert entry.pin == f"sha256:{descriptor_sha256(tool)}"
        assert list(entry.params) == list(tool["inputSchema"].get("properties", {}))
        assert all(param.kind is None for param in entry.params.values())


@pytest.mark.skipif(bool(load_registry().stubs()), reason="registry entries are TODO(labels)")
@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to run the servers' --manifest")
def test_the_registry_covers_every_server_manifest():
    """Fail when a server has a tool, or a descriptor hash, that the registry lacks."""
    registry = load_registry()
    for server in registry.servers:
        output = subprocess.run(
            ["uv", "run", "-q", "--project", f"apps/mcp-servers/{server}", f"{server}-server"]
            + ["--manifest"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for tool in json.loads(output)["tools"]:
            entry = registry.tool(server, tool["name"])
            assert entry is not None, f"{server}.{tool['name']} is not in the registry"
            assert (
                entry.pin == f"sha256:{tool['descriptor_sha256']}"
            ), f"{server}.{tool['name']}: the registry's pin is not the manifest's"
