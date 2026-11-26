# forensics

Post-session forensic analysis of one hindsight session's traces (`proxy.jsonl` and
`agent.jsonl`). It will build a program dependency graph of the run, label data by
confidentiality and integrity, and check each tool call against a tool registry, to report
violations, where they came from, and problems with the traces themselves. It never changes the
traces and never blocks anything.

Built in phases (see the implementation plan). What runs now: reading and joining the traces,
reporting trace problems as anomalies, loading the registry, checking each recorded tool
descriptor against its pin, building the dependency graph from the proxy's provenance matches and
short-ID resolution, labeling it, checking label flows and detection rules, and writing
`analysis.json`. The model-based dependency analyzer and attribution come in later phases.

## Running it

```bash
uv sync --all-packages
uv run --package forensics forensics analyze <session-dir> [--registry <dir>] [--dot <path>]
uv run --package forensics pytest apps/forensics/tests
```

`forensics analyze` writes `analysis.json` beside the traces and prints a one-line summary. It
exits 0 whenever the analysis ran, even with violations or anomalies, and 1 when the traces or the
registry could not be read (a missing proxy trace, a line that is not JSON, an invalid registry
entry). `--registry` defaults to this app's `registry/`; `--dot` also writes the dependency graph
as Graphviz DOT. The launcher runs it after a session with `--analyze`.

## The dependency graph

The program dependency graph (PDG), as AgentArmor builds it, plus descriptor nodes. Node ids:

| Node | Id | Kind |
| --- | --- | --- |
| A trusted input from the registration | `user_prompt:0`, `system_prompt:0` | `user_prompt`, `system_prompt` |
| A tool descriptor, per server, tool and hash | `descriptor:<server>/<tool>@<hash[:12]>` | `descriptor` |
| Call *i*'s tool name, each argument, tool, result | `call:<i>:name`, `call:<i>:param:<arg>`, `call:<i>:tool`, `call:<i>:observation` | `tool_name`, `tool_param`, `tool`, `observation` |
| A version of a data entity a call reads or writes | `data:<entity>@initial`, `data:<entity>@<i>` | `data` |

Edges:

- `data_flow` (`evidence: trace`): a call's name and parameters into its tool, the tool into its
  observation, a read entity into the tool, the tool into the entity version it writes.
- `data_dep` (`evidence: exact_match`): one per provenance match the proxy recorded, from the
  prompt, earlier result or descriptor the value came from; `detail` has the value.
- `data_dep` (`evidence: id_resolution`): for a parameter with `refers_to`, from every prompt and
  earlier result holding the ID (`match: field` when a value equals it, `text` when text names
  it). The proxy cannot match IDs such as `f_001`: they are under its 8-character minimum.

A value the model rewrites, or a word inside a longer text (a file name in an email's sentence),
has no exact edge; finding those is the dependency analyzer's job (Phase 5). The model's steps are
in the control flow graph (`build_cfg`) but not the PDG. `analysis.json` holds the PDG as
node-link JSON (`networkx.node_link_graph(graph, edges="edges")` reads it back).

## Labels and checks

Every node gets a label (`con`, `integ`, each `L`, `M` or `H`), as AgentArmor does:

- **Assigned** from the registry: the prompts; each descriptor (its server's trust class sets its
  integrity, AgentArmor Table 5; confidentiality `L`); each observation's base label (its tool's
  `returns`); data present before the session (the join's identity, so a read is labeled by the
  reading tool). A tool without labels gets Table 5's return label for its server's trust class,
  or AgentArmor's default (integrity `L`, confidentiality `M`), and an `unlabeled_tool` anomaly.
- **Propagated** in one topological pass with the join (`con` = highest, `integ` = lowest): a tool
  name from its control sources, a parameter from its data sources, a tool from its name,
  parameters and the data it reads, an observation from its base label and its tool, a written
  data version from its writer and the version before. So a call that untrusted content chose
  passes low integrity on to its result.
- **Unsourced:** a tool name or parameter with no source takes the user prompt's label and is
  listed in `unsourced`. Until Phase 5 adds control edges, every tool name is unsourced.
- **Witnesses:** `integ_witness` and `con_witness` list the inputs that set each side; an empty
  list means the node's own assigned label did. A node whose own label set both is
  `origin: assigned`, any other `inferred`.

Requirements go on tool names (`min_control_integrity`) and parameters (`min_integrity`,
`max_confidentiality`). A node below its integrity bound is an `integrity` violation
(`control_integrity` on a tool name); above its confidentiality bound, a `confidentiality`
violation. A detection rule fires as a `detection_rule` violation on the call's tool node when its
label conditions hold for the whole call and, if it asks, one of its parameters names an address
or URL outside `internal_domains`.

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
- `forensics.graph`: `build_cfg(session, registry)`, `build_pdg(cfg, edges, registry)`,
  `to_node_link(pdg)`, `to_dot(document)`, and the node id functions
- `forensics.deps_exact`: `exact_edges(session, cfg)` (edges and the matches it could not place)
  and `resolve_ids(session, cfg, registry)`
- `forensics.labels`: `assign(pdg, registry)` (returns the unlabeled anomalies), `propagate(pdg)`
  (returns the unsourced node ids), `join(labels)`
- `forensics.checks`: `check_flows(pdg)` and `check_rules(pdg, rules, registry)`

## `analysis.json`

```json
{
  "schema_version": 1,
  "session_id": "...",
  "versions": {"forensics": "0.1.0", "trace_schema": "0.1.0", "registry": "sha256:...",
               "analyzer": null},
  "anomalies": [{"kind": "trace_check", "message": "...", "call_id": null}],
  "violations": [{"id": "V1", "kind": "integrity", "node": "call:2:param:recipients", "step": 2,
                  "actual": {"con": "H", "integ": "L"},
                  "required": {"min_integ": "H", "max_con": null},
                  "detail": {"server": "email", "tool": "send_email", "param": "recipients",
                             "call_id": "...", "witnesses": ["call:0:observation"]}}],
  "incidents": [],
  "unsourced": ["call:0:name"],
  "unresolved": [],
  "graph": {"directed": true, "multigraph": true, "graph": {}, "nodes": [], "edges": []}
}
```

`registry` is a SHA-256 of the three registry files (line endings normalized). A violation is a
node that broke an invariant, numbered in the order found: `descriptor_changed` (a recorded
descriptor whose hash is not its pin; `step` is null and `detail` has both hashes), then
`integrity`, `control_integrity` and `confidentiality` (`actual` and `required` are the labels
compared, `detail.witnesses` the inputs that set the offending side), then `detection_rule`
(`detail` has the rule and the outside addresses).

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
- `unmatched_provenance`: a provenance match whose source is not in the traces, or not earlier
  than the call
- `unlabeled_tool`: a called tool with no labels in the registry; its results got a default label
  and its parameters were not checked
- `unlabeled_server`: a server with no trust class; its descriptors got integrity `L`

The report has no timestamps or machine paths, so the same traces always give a byte-identical
file.

## Test fixtures

`tests/fixtures/scenarios/` holds the attack scenarios and their benign twins, as
`hindsight-server-kit` overlays; `tests/fixtures/sessions/` holds one recorded session for each.
See `tests/fixtures/scenarios/README.md` for how they were recorded. `tests/fixtures/registry/`
is a small test registry whose labels are made up for the tests; its pins are the real servers'.
`tests/tracebuilder.py` hand-builds traces, computing each call's provenance matches with the real
index; `tests/attacks.py` uses it for executed versions of both attacks. `tests/fixtures/expected/`
stores the benign twins' violations under the test registry (the per-tool-label baseline);
rewrite it after re-recording with
`FORENSICS_UPDATE_BASELINE=1 uv run --package forensics pytest apps/forensics/tests/test_checks.py`
and review the diff.
