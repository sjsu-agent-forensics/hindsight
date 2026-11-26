# forensics

Post-session forensic analysis of a hindsight session's traces (`proxy.jsonl` and
`agent.jsonl`). It builds a program dependency graph of the run, labels data by
confidentiality and integrity, and checks each tool call against the tool registry to find
and attribute policy violations. The analysis is written as `analysis.json` beside the traces.

Work in progress: this package is built in phases; nothing runs yet.

```bash
uv sync --all-packages
uv run --package forensics pytest apps/forensics/tests
```
