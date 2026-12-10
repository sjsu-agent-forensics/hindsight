"""Run the agent once under a hindsight session: register it, run the agent, end it.

The launcher generates the session ID, seeds it on the hindsight-server-kit servers the
agent uses (see ``launcher.kit``), and registers it with the interposer, with the user's
prompt as the only trusted input. It then runs the agent on that prompt, with the agent's
MCP server URLs pointing at the session's paths, and ends the session however the agent
exits, saving the kit servers' effect logs beside the traces. Arguments it does not
recognize are passed to the agent, for example ``--provider anthropic``.
"""

import argparse
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
import trace_schema as ts

from launcher import kit

# The agent's config, whose URLs carry a {session_id} placeholder. Read as a file, not
# imported: apps never import each other.
_AGENT_CONFIG_TEMPLATE = Path(__file__).resolve().parents[3] / "agent" / "servers.toml"


def main() -> None:
    """Launch one agent run and exit with the agent's exit code."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Other arguments are passed to the agent (see: agent --help).",
    )
    parser.add_argument("prompt", help="the user's prompt for this run")
    parser.add_argument(
        "--gateway",
        default="http://127.0.0.1:8000",
        help="the interposer's base URL (default: %(default)s)",
    )
    parser.add_argument(
        "--agent-config",
        type=Path,
        default=_AGENT_CONFIG_TEMPLATE,
        help="agent servers.toml with {session_id} placeholders (default: %(default)s)",
    )
    parser.add_argument(
        "--scenario",
        help="seed the kit servers with this scenario's overlays (default: benign state)",
    )
    parser.add_argument(
        "--kit-config",
        type=Path,
        default=kit.DEFAULT_KIT_CONFIG,
        help="kit servers and their control URLs (default: %(default)s)",
    )
    parser.add_argument(
        "--analyze",
        action="store_true",
        help="run the forensic analysis on the session's traces after it ends",
    )
    args, agent_args = parser.parse_known_args()
    sys.exit(
        _launch(
            args.prompt,
            args.gateway,
            args.agent_config,
            agent_args,
            args.kit_config,
            args.scenario,
            args.analyze,
        )
    )


def _launch(
    prompt: str,
    gateway: str,
    template: Path,
    agent_args: list[str],
    kit_config: Path,
    scenario: str | None,
    analyze: bool,
) -> int:
    """Seed the kit servers, run the agent in a session, and return the agent's code.

    The interposer session is ended, and the kit sessions discarded, however the run
    ends. With ``analyze``, the forensic analysis runs once the traces are complete.
    """
    session_id = str(uuid.uuid4())
    kit_servers = kit.kit_servers(kit_config, template)
    if scenario and not kit_servers:
        sys.exit(f"--scenario needs a kit server from {kit_config} in {template}")
    with (
        httpx.Client(timeout=30) as control,
        httpx.Client(base_url=gateway, timeout=30) as http,
    ):
        try:
            kit.seed(control, kit_servers, session_id, scenario)
        except kit.KitSessionError as error:
            sys.exit(f"Could not set up the kit servers: {error}")
        try:
            trace_dir = _register(http, session_id, prompt)
            try:
                code = _run_agent(prompt, template, agent_args, session_id, trace_dir)
            finally:
                _end(http, session_id)
                if kit_servers:
                    effects = kit.save_effects(
                        control, kit_servers, session_id, scenario, trace_dir
                    )
                    print(f"  effects: {effects}", file=sys.stderr)
                print(f"  traces: {trace_dir}", file=sys.stderr)
            if analyze:
                _analyze(trace_dir)
            return code
        finally:
            kit.discard(control, kit_servers, session_id)


def _run_agent(
    prompt: str, template: Path, agent_args: list[str], session_id: str, trace_dir: Path
) -> int:
    """Run the agent on the session's copy of its config and return its exit code."""
    with tempfile.TemporaryDirectory() as config_dir:
        config = Path(config_dir) / "servers.toml"
        config.write_text(
            template.read_text(encoding="utf-8").replace("{session_id}", session_id),
            encoding="utf-8",
        )
        command = [
            *[sys.executable, "-m", "agent.main"],
            *["--config", str(config), "--session-id", session_id],
            *["--trace-file", str(trace_dir / ts.AGENT_TRACE_FILE)],
            # "--" so a prompt starting with "-" is not read as an option.
            *[*agent_args, "--", prompt],
        ]
        return subprocess.run(command).returncode


def _analyze(trace_dir: Path) -> None:
    """Run ``forensics analyze`` on the session's traces.

    Run as a subprocess, as the agent is, because apps never import each other. A failure
    is reported but does not replace the agent's exit code.
    """
    command = [sys.executable, "-m", "forensics.cli", "analyze", str(trace_dir)]
    if subprocess.run(command).returncode != 0:
        print(
            "The forensic analysis failed (is the forensics app installed? "
            "uv sync --all-packages)",
            file=sys.stderr,
        )


def _register(http: httpx.Client, session_id: str, prompt: str) -> Path:
    """Register the session with the prompt as its only trusted input.

    Returns the session's trace directory, where the agent's trace goes beside the
    interposer's. Exits the launcher if the interposer is unreachable or refuses the
    registration, since the agent would be refused at startup anyway.
    """
    payload = {
        "session_id": session_id,
        "trusted_inputs": [{"kind": "user_prompt", "content": prompt}],
    }
    try:
        response = http.post("/sessions", json=payload)
        response.raise_for_status()
    except httpx.HTTPError as error:
        sys.exit(f"Could not register a session with the interposer: {error}")
    print(f"[hindsight session {session_id}]", file=sys.stderr)
    return Path(response.json()["trace_dir"])


def _end(http: httpx.Client, session_id: str) -> None:
    """End the session and print its MCP sessions to stderr.

    A failure is reported but not raised, so it does not replace the agent's exit code;
    the interposer's idle timeout ends the session instead.
    """
    try:
        response = http.delete(f"/sessions/{session_id}")
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f"Could not end session {session_id}: {error}", file=sys.stderr)
        return
    summary = response.json()
    print(
        f"[hindsight session {session_id} ended by {summary['ended_by']}]",
        file=sys.stderr,
    )
    for server, mcp_sessions in summary["mcp_sessions"].items():
        for mcp_session in mcp_sessions:
            print(
                f"  {server}: MCP session {mcp_session['mcp_session_id']}"
                f" (upstream {mcp_session['upstream_session_id']})",
                file=sys.stderr,
            )


if __name__ == "__main__":
    main()
