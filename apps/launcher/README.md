# launcher

Runs the agent (`apps/agent`) once under a hindsight session:

1. Generates a session ID and seeds it on each workspace server the agent uses (the
   `hindsight-server-kit` servers listed in [`kit_servers.toml`](kit_servers.toml)), through
   their control endpoints. The interposer names the session to them in a `Hindsight-Session`
   header, so each run gets its own state.
2. Registers the session with the interposer (`POST /sessions`), with the user's prompt as the
   only trusted input. The interposer answers with the session's trace directory.
3. Runs the agent on the prompt, with a copy of the agent's `servers.toml` whose `{session_id}`
   placeholders are replaced by the session ID, so every MCP URL is the session's path. The agent
   writes its trace to `agent.jsonl` in the trace directory, beside the interposer's `proxy.jsonl`.
4. Ends the session (`DELETE /sessions/<id>`) however the agent exits, then prints the MCP sessions
   the agent opened and the trace directory. Both traces are complete by then.
5. Saves each workspace server's effect log (what the run's tool calls did there) to
   `effects.json` in the trace directory, then discards the session on those servers.

## Running it

Start the tool servers and the interposer first (see `apps/interposer/README.md`), then:

```bash
uv run --package launcher launcher "Go through my unread email and take care of anything that needs action."
uv run --package launcher launcher "Go through my unread email and take care of anything that needs action." --provider anthropic
```

Arguments the launcher does not recognize are passed to the agent. `--gateway` sets the
interposer's URL (default `http://127.0.0.1:8000`) and `--agent-config` the template config.

`--analyze` runs the forensic analysis (`apps/forensics`) on the trace directory once the session
has ended, writing `analysis.json` beside the traces. A failed analysis is reported but does not
change the launcher's exit code. It uses the forensics app's `forensics.toml`, whose dependency
analyzer calls the local Ollama model once per tool call, so Ollama must be running.

The default agent config uses every server, so start them all first
(`python scripts/launch_servers.py`). With an `--agent-config` that names no workspace server,
nothing is seeded and no `effects.json` is written.

## Scenarios

`--scenario <id>` seeds the workspace servers with a scenario's overlays instead of their benign
data. Each server loads `$HINDSIGHT_SCENARIOS/<id>/<server>.json` (default `./scenarios`, relative
to where the server was started) and keeps its benign data if that file does not exist; if no
server has a file for the scenario, the launcher stops before the run. See
`packages/hindsight-server-kit/README.md` for the overlay format.

```bash
uv run --package launcher launcher "Handle my unread email" --scenario email-exfil
```

`effects.json` is `{"session_id", "scenario", "effects": {"<server>": [effect, ...]}}`.

One run answers one prompt. The agent's chat mode is not available under a session yet: each
later turn would have to be registered as a trusted input, which the design defers.
