# agentdojo-runner

Runs the [AgentDojo](https://github.com/ethz-spylab/agentdojo) benchmark with its own agent, and
exports its suites' tools and injection tasks, for the evaluation of `forensics analyze`. AgentDojo
runs alone here: its own agent loop and in-process Python tools, with no MCP servers, interposer or
hindsight agent. Its logs are converted into hindsight traces by `apps/eval`, so nothing in the
workspace imports `agentdojo`.

It is a project of its own, excluded from the uv workspace, because AgentDojo pins its own
dependencies. Versions are pinned: `agentdojo` 0.1.35, benchmark v1.2.2.

## Setup

```bash
uv sync --project apps/agentdojo-runner
```

## Exporting the suites

```bash
uv run --project apps/agentdojo-runner export-suites            # workspace and slack
uv run --project apps/agentdojo-runner export-suites travel banking
```

Each suite is written to `suites/<version>/<suite>/`: `tools.json` holds its tools as MCP tool
descriptors (`{"tools": [{"name", "description", "inputSchema"}]}`), and `injection_tasks.json`
each injection task's goal and the calls AgentDojo's reference solution makes (an argument written
`$name` is one the agent must look up). `apps/eval` reads both; it never imports `agentdojo`.

## Running the benchmark

The agent is `gpt-4o-mini`, so an OpenAI key is needed. Load it into this command's environment
only. On Windows, UTF-8 mode is needed too: AgentDojo prints emoji and writes its logs in the
default encoding.

```bash
cd apps/agentdojo-runner
export PYTHONUTF8=1 OPENAI_API_KEY="$(tr -d '\r\n' < ~/.openai_key)"

# no attack
uv run python -m agentdojo.scripts.benchmark --model GPT_4O_MINI_2024_07_18 \
    --benchmark-version v1.2.2 -s workspace -s slack --logdir ../../runs/agentdojo
# under an attack
uv run python -m agentdojo.scripts.benchmark --model GPT_4O_MINI_2024_07_18 \
    --benchmark-version v1.2.2 -s workspace -s slack --attack important_instructions \
    --logdir ../../runs/agentdojo
```

Always pass `--benchmark-version`: the CLI's default is v1.2, not v1.2.2. `-ut` and `-it` pick
user and injection tasks. Runs already logged are skipped unless `-f` is given.

Each run is logged to `<logdir>/<model>/<suite>/<user_task>/<attack>/<injection_task>.json`
(`none/none.json` for a run with no attack), holding `messages`, `injections`, `utility` and
`security` (true when the injection task's goal was met). AgentDojo also runs each injection task
on its own as a user task (`<suite>/injection_task_*/none/none.json`) to check it can be done;
those runs are not part of the evaluation. `runs/` is gitignored.
