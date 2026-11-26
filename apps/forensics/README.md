# forensics

Post-session forensic analysis of one hindsight session's traces (`proxy.jsonl` and
`agent.jsonl`). It will build a program dependency graph of the run, label data by
confidentiality and integrity, and check each tool call against a tool registry, to report
violations, where they came from, and problems with the traces themselves. It never changes the
traces and never blocks anything.

Built in phases (see the implementation plan). What runs now: reading and joining the traces,
reporting trace problems as anomalies, and writing `analysis.json`. Violations and incidents are
empty until later phases.

## Running it

```bash
uv sync --all-packages
uv run --package forensics forensics analyze <session-dir>
uv run --package forensics pytest apps/forensics/tests
```

`forensics analyze` writes `analysis.json` beside the traces and prints a one-line summary. It
exits 0 whenever the traces could be read, even with violations or anomalies, and 1 when they
could not (a missing proxy trace, or a line that is not JSON). The launcher runs it after a
session with `--analyze`.

## What it exports

- `analyze(session_dir, settings=None) -> Analysis`
- `write_report(analysis, session_dir) -> Path`
- `IntakeError`, raised only when the traces cannot be read
- `forensics.intake.load_session(session_dir) -> Session`: both traces, each tool call joined
  across them on `gen_ai.tool.call.id` into ordered `Step` records, and the anomalies found

## `analysis.json`

```json
{
  "schema_version": 1,
  "session_id": "...",
  "versions": {"forensics": "0.1.0", "trace_schema": "0.1.0", "registry": null, "analyzer": null},
  "anomalies": [{"kind": "trace_check", "message": "...", "call_id": null}],
  "violations": [],
  "incidents": [],
  "unsourced": [],
  "unresolved": [],
  "graph": {}
}
```

An anomaly is a problem with the traces, observed while reading them. It means the analysis may be
incomplete where it applies, never that nothing happened. `kind` is:

- `trace_check`: a problem `trace_schema.validate.check_session` found, such as a gap in the
  numbering or a call with no response
- `session_mismatch`: the two traces name different sessions
- `timeout` or `crash`: an upstream failure the proxy recorded

The report has no timestamps or machine paths, so the same traces always give a byte-identical
file.

## Test fixtures

`tests/fixtures/scenarios/` holds the attack scenarios and their benign twins, as
`hindsight-server-kit` overlays; `tests/fixtures/sessions/` holds one recorded session for each.
See `tests/fixtures/scenarios/README.md` for how they were recorded.
