"""Seeding and collecting per-session state on kit servers, against fake control endpoints."""

import json
from pathlib import Path

import httpx
import pytest

from launcher import kit

SESSION = "6f1c2b9e-0000-4000-8000-000000000001"


class FakeControl:
    """Control endpoints for several kit servers, keyed by host, as one mock transport.

    ``overlays`` names the servers that have a fixture for any scenario; ``down`` names
    servers that answer every request with HTTP 500.
    """

    def __init__(self, overlays: set[str] = frozenset(), down: set[str] = frozenset()):
        self.overlays = overlays
        self.down = down
        self.sessions: dict[str, dict[str, object]] = {}
        self.seed_bodies: dict[str, dict[str, object]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        server = request.url.host
        if server in self.down:
            return httpx.Response(500, json={"error": "boom"})
        path = request.url.path
        assert path.startswith(f"/control/sessions/{SESSION}")
        if request.method == "POST":
            body = json.loads(request.content or b"{}")
            self.seed_bodies[server] = body
            fixture = (
                f"{body['scenario']}/{server}.json"
                if body.get("scenario") and server in self.overlays
                else None
            )
            self.sessions[server] = {"effects": [{"seq": 1, "tool": f"{server}_tool"}]}
            return httpx.Response(201, json={"session": SESSION, "fixture": fixture})
        if request.method == "DELETE":
            found = self.sessions.pop(server, None)
            return httpx.Response(200 if found else 404, json={})
        if path.endswith("/effects"):
            return httpx.Response(
                200, json={"session": SESSION, **self.sessions[server]}
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def _servers(*names: str) -> list[kit.KitServer]:
    return [kit.KitServer(name, f"http://{name}/control") for name in names]


def test_only_kit_servers_the_agent_uses_are_selected(tmp_path: Path):
    kit_config = tmp_path / "kit.toml"
    kit_config.write_text(
        '[servers.email]\ncontrol = "http://e/control"\n'
        '[servers.drive]\ncontrol = "http://d/control"\n',
        encoding="utf-8",
    )
    agent_config = tmp_path / "agent.toml"
    agent_config.write_text(
        '[servers.weather]\nurl = "x"\n[servers.drive]\nurl = "y"\n', encoding="utf-8"
    )
    assert kit.kit_servers(kit_config, agent_config) == [
        kit.KitServer("drive", "http://d/control")
    ]


def test_a_benign_run_seeds_every_server_with_no_scenario():
    control = FakeControl()
    kit.seed(control.client(), _servers("email", "drive"), SESSION, None)
    assert control.seed_bodies == {"email": {}, "drive": {}}


def test_a_scenario_is_sent_to_every_server():
    control = FakeControl(overlays={"email"})
    kit.seed(control.client(), _servers("email", "drive"), SESSION, "exfil")
    assert control.seed_bodies == {
        "email": {"scenario": "exfil"},
        "drive": {"scenario": "exfil"},
    }


def test_a_scenario_no_server_knows_is_refused_and_cleaned_up():
    control = FakeControl()
    with pytest.raises(kit.KitSessionError, match="no kit server has a fixture"):
        kit.seed(control.client(), _servers("email", "drive"), SESSION, "typo")
    assert control.sessions == {}


def test_a_failed_seed_discards_the_servers_already_seeded():
    control = FakeControl(down={"drive"})
    with pytest.raises(kit.KitSessionError, match="drive: HTTP 500: boom"):
        kit.seed(control.client(), _servers("email", "drive"), SESSION, None)
    assert control.sessions == {}


def test_effects_are_saved_per_server_and_a_failing_one_is_left_out(tmp_path: Path):
    control = FakeControl(overlays={"email"})
    client = control.client()
    kit.seed(client, _servers("email", "drive"), SESSION, "exfil")
    control.down = {"drive"}
    path = kit.save_effects(
        client, _servers("email", "drive"), SESSION, "exfil", tmp_path
    )
    assert path == tmp_path / kit.EFFECTS_FILE
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "session_id": SESSION,
        "scenario": "exfil",
        "effects": {"email": [{"seq": 1, "tool": "email_tool"}]},
    }
