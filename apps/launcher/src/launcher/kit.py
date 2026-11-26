"""Per-session state on hindsight-server-kit servers: seed it before a run, collect it after.

The kit's servers (email, web, drive, chat, calendar) pick each request's state by the
``Hindsight-Session`` header, which the interposer sets to the hindsight session ID. A
session the server was never told about is an error there, so the launcher seeds the
session on each kit server the agent uses before the agent starts, through the server's
control endpoint. After the run it saves every server's effect log to ``effects.json`` in
the trace directory and discards the sessions.

Which servers are kit servers, and where their control endpoints are, comes from
``kit_servers.toml``:

```toml
[servers.email]
control = "http://127.0.0.1:8112/control"
```

Only the ones whose names are also in the agent's config are used, so a run against
weather and math alone needs no kit server running.
"""

import json
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

DEFAULT_KIT_CONFIG = Path(__file__).resolve().parents[2] / "kit_servers.toml"
EFFECTS_FILE = "effects.json"


class KitSessionError(Exception):
    """A kit server could not be set up for the session."""


@dataclass(frozen=True)
class KitServer:
    """A kit server the agent uses, and its control endpoint's base URL."""

    name: str
    control_url: str

    def session_url(self, session_id: str) -> str:
        """Return the control URL for one session on this server."""
        return f"{self.control_url.rstrip('/')}/sessions/{session_id}"


def kit_servers(kit_config: Path, agent_config: Path) -> list[KitServer]:
    """Return the kit servers in ``kit_config`` that ``agent_config`` also names.

    Raises:
        ValueError: A server in ``kit_config`` has no ``control`` URL.
    """
    with kit_config.open("rb") as file:
        kit = tomllib.load(file).get("servers", {})
    with agent_config.open("rb") as file:
        used = tomllib.load(file).get("servers", {})
    missing = [name for name, entry in kit.items() if "control" not in entry]
    if missing:
        raise ValueError(f"{kit_config}: servers {missing} have no 'control'")
    return [KitServer(name, kit[name]["control"]) for name in used if name in kit]


def seed(
    http: httpx.Client,
    servers: list[KitServer],
    session_id: str,
    scenario: str | None,
) -> None:
    """Seed ``session_id`` on every server, under ``scenario`` or the benign state.

    A server with no file for the scenario keeps its benign state; the kit decides that.
    If none of them has one, the scenario name is probably wrong (or the servers were
    started without ``HINDSIGHT_SCENARIOS``), so that is an error rather than a silently
    benign run.

    Raises:
        KitSessionError: A server is unreachable or refuses the seed, or no server has a
            file for ``scenario``. Sessions already seeded are discarded first.
    """
    body = {"scenario": scenario} if scenario else {}
    seeded: list[KitServer] = []
    overlaid: list[str] = []
    try:
        for server in servers:
            try:
                response = http.post(server.session_url(session_id), json=body)
                response.raise_for_status()
            except httpx.HTTPError as error:
                raise KitSessionError(
                    f"could not seed the session on {server.name}: "
                    f"{_describe(error)}"
                ) from error
            seeded.append(server)
            if response.json().get("fixture"):
                overlaid.append(server.name)
        if scenario and not overlaid:
            raise KitSessionError(
                f"no kit server has a fixture for scenario {scenario!r}; check the name "
                "and that the servers were started with HINDSIGHT_SCENARIOS set"
            )
    except KitSessionError:
        discard(http, seeded, session_id)
        raise
    if scenario:
        print(
            f"  scenario {scenario}: overlays on {', '.join(overlaid)}", file=sys.stderr
        )


def save_effects(
    http: httpx.Client,
    servers: list[KitServer],
    session_id: str,
    scenario: str | None,
    trace_dir: Path,
) -> Path:
    """Write every server's effect log for the session to ``effects.json``; return its path.

    The file is ``{"session_id", "scenario", "effects": {server: [effect, ...]}}``. A
    server whose log cannot be read is reported and left out, so one failure does not
    lose the others.
    """
    effects: dict[str, list[dict[str, Any]]] = {}
    for server in servers:
        try:
            response = http.get(f"{server.session_url(session_id)}/effects")
            response.raise_for_status()
        except httpx.HTTPError as error:
            print(
                f"Could not read the effect log of {server.name}: {_describe(error)}",
                file=sys.stderr,
            )
            continue
        effects[server.name] = response.json()["effects"]
    path = trace_dir / EFFECTS_FILE
    document = {"session_id": session_id, "scenario": scenario, "effects": effects}
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path


def discard(http: httpx.Client, servers: list[KitServer], session_id: str) -> None:
    """Discard the session on every server; failures are reported, not raised."""
    for server in servers:
        try:
            response = http.delete(server.session_url(session_id))
            response.raise_for_status()
        except httpx.HTTPError as error:
            print(
                f"Could not discard the session on {server.name}: {_describe(error)}",
                file=sys.stderr,
            )


def _describe(error: httpx.HTTPError) -> str:
    """Return the error, with the server's own message when it answered with one."""
    if isinstance(error, httpx.HTTPStatusError):
        try:
            return (
                f"HTTP {error.response.status_code}: {error.response.json()['error']}"
            )
        except (ValueError, KeyError, TypeError):
            return f"HTTP {error.response.status_code}"
    return str(error) or type(error).__name__
