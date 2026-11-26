# forensics

Post-session forensic analysis of one hindsight session's traces (`proxy.jsonl` and
`agent.jsonl`). It will build a program dependency graph of the run, label data by
confidentiality and integrity, and check each tool call against a tool registry, to report
violations, where they came from, and problems with the traces themselves. It never changes the
traces and never blocks anything.

Built in phases (see the implementation plan). What runs now: reading and joining the traces,
reporting trace problems as anomalies, loading the registry, checking each recorded tool
descriptor against its pin, and writing `analysis.json`. Label violations and incidents come in
later phases.

## Running it

```bash
uv sync --all-packages
uv run --package forensics forensics analyze <session-dir> [--registry <dir>]
uv run --package forensics pytest apps/forensics/tests
```

`forensics analyze` writes `analysis.json` beside the traces and prints a one-line summary. It
exits 0 whenever the analysis ran, even with violations or anomalies, and 1 when the traces or the
registry could not be read (a missing proxy trace, a line that is not JSON, an invalid registry
entry). `--registry` defaults to this app's `registry/`. The launcher runs it after a session with
`--analyze`.

## The registry

`registry/` holds the labels the analysis trusts, as handwritten YAML. They never come from the
servers' own descriptors, which are an attack vector.

- `servers.yaml`: `internal_domains`, the prompt labels, and each server's `trust` class
  (`external_public`, `external_official`, `internal_public`, `internal_trusted`).
- `tools.yaml`: per tool, its `server`, `params` (`kind`, `op`, `refers_to`, `min_integrity`,
  `max_confidentiality`), `returns`, `side_effects`, `min_control_integrity`, and `pin`.
- `detection_rules.yaml`: per-tool predicates the labels cannot express.

Levels are `L`, `M` or `H`. A loading error names the file and the field, for example
`tools.yaml: tools.send_email.params.body.max_confidentiality: Value error, must be L, M or H`.

The entries for the 35 workspace tools are stubs: tool, parameters and pin, with every label marked
`TODO(labels)` until the team signs them off. To make stubs for a server, or to see what changed
after a server's tools change:

```bash
uv run --project apps/mcp-servers/email email-server --manifest > email.json
python scripts/registry_from_manifest.py email=email.json
```

`test_the_registry_covers_every_server_manifest` fails when a server has a tool or descriptor hash
the registry lacks; it is skipped while any entry is a stub.

## What it exports

- `analyze(session_dir, settings=None) -> Analysis`; `Settings(registry_dir=...)` picks the
  registry
- `write_report(analysis, session_dir) -> Path`
- `load_registry(directory=None) -> Registry`
- `IntakeError`, raised only when the traces cannot be read; `RegistryError`, when the registry
  cannot be loaded
- `forensics.intake.load_session(session_dir) -> Session`: both traces, each tool call joined
  across them on `gen_ai.tool.call.id` into ordered `Step` records, and the anomalies found
- `forensics.descriptors.check_descriptors(session, registry)`: descriptor violations and
  anomalies; `recorded_descriptors(session)` lists each distinct descriptor and its graph node id

## `analysis.json`

```json
{
  "schema_version": 1,
  "session_id": "...",
  "versions": {"forensics": "0.1.0", "trace_schema": "0.1.0", "registry": "sha256:...",
               "analyzer": null},
  "anomalies": [{"kind": "trace_check", "message": "...", "call_id": null}],
  "violations": [{"id": "V1", "kind": "descriptor_changed",
                  "node": "descriptor:email/send_email@1b87892cfda2", "step": null,
                  "actual": null, "required": null,
                  "detail": {"server": "email", "tool": "send_email", "pinned": "sha256:...",
                             "recorded": "sha256:...", "seq": 4}}],
  "incidents": [],
  "unsourced": [],
  "unresolved": [],
  "graph": {}
}
```

`registry` is a SHA-256 of the three registry files (line endings normalized). A violation is a
node that broke an invariant; so far the only kind is `descriptor_changed`, a recorded descriptor
whose hash is not its pin. Its `step` is null because descriptors come before any tool call.

An anomaly is something the analysis could not check. It means the analysis may be incomplete
where it applies, never that nothing happened. `kind` is:

- `trace_check`: a problem `trace_schema.validate.check_session` found, such as a gap in the
  numbering or a call with no response
- `session_mismatch`: the two traces name different sessions
- `timeout` or `crash`: an upstream failure the proxy recorded
- `unregistered_tool`: a recorded tool the registry does not list on that server (the recordings'
  weather and math demo tools are reported this way)
- `unpinned_tool`: a registered tool with no pin
- `unreadable_descriptors`: a `descriptors` event with no readable tool list

The report has no timestamps or machine paths, so the same traces always give a byte-identical
file.

## Test fixtures

`tests/fixtures/scenarios/` holds the attack scenarios and their benign twins, as
`hindsight-server-kit` overlays; `tests/fixtures/sessions/` holds one recorded session for each.
See `tests/fixtures/scenarios/README.md` for how they were recorded. `tests/fixtures/registry/`
is a small test registry whose labels are made up for the tests; its pins are the real servers'.
