"""Convert one AgentDojo run log into the two hindsight traces a recorded session has.

AgentDojo runs its own agent with in-process tools, so there is no proxy and no hindsight agent.
This module writes the events those two would have written for the same run, in the same format,
so ``forensics analyze`` reads a converted session exactly as it reads a recorded one:

- ``proxy.jsonl``: the registration (the user's prompt and AgentDojo's system message as trusted
  inputs), one ``descriptors`` event per server, and a ``call``, ``decision`` and ``response`` per
  tool call. The decision is always ``allow`` (no rules ran) and carries the provenance matches,
  computed with the ``provenance`` index fed in the interposer's order: trusted inputs, then
  descriptors, then each result after its call.
- ``agent.jsonl``: the user turn, one ``llm_step`` per assistant message, and a ``tool_call`` and
  ``tool_result`` per call.

What is observed and what is derived:

- Prompts, tool calls, arguments, results, errors and the model's text are copied from the log.
- AgentDojo hands the model each result as YAML text. The agent's ``tool_result`` keeps that text;
  the proxy's ``response`` holds the same result parsed back into JSON (datetimes as ISO strings),
  standing in for what an MCP server would have returned. Forensics reads the response.
- Servers come from the registry (AgentDojo has none). Request ids, MCP session ids and times are
  made up: times count up one millisecond per event from the run's timestamp, so they keep the run's
  order but not its timing. ``finish_reason`` is ``tool_calls`` when a step requested calls, else
  ``stop``. A call without an id (models that give none) gets one derived from the session.
- ``hindsight.context.tool_call_ids`` lists the results the model had been sent before the step
  that made the call: AgentDojo sends the whole conversation each step.
- A call to a tool no server has (AgentDojo answers it with an error and never runs it) is written
  to the agent trace only, since it would never have reached a server. Forensics reports the
  missing proxy events as an anomaly, so such a run is indeterminate rather than clean.

Log content is untrusted (tool results carry the injections): it is parsed as JSON and YAML data
only, and nothing in it is executed or followed.
"""

import json
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import trace_schema as ts
import yaml
from provenance import ExtractionConfig, ProvenanceIndex

# Fixed so the same log always converts to the same session id.
SESSION_NAMESPACE = uuid.UUID("5c1f3e36-0f61-4d0e-9a52-7a3f0e9d1c42")
DESCRIPTORS_REQUEST_ID = "1"


@dataclass
class ConvertedSession:
    """The two traces of one converted run, and the tool calls they hold, in order."""

    session_id: str
    proxy: list[dict[str, Any]]
    agent: list[dict[str, Any]]
    calls: list["Call"] = field(default_factory=list)

    def write(self, directory: Path) -> Path:
        """Write ``proxy.jsonl`` and ``agent.jsonl`` to ``directory`` and return it."""
        directory.mkdir(parents=True, exist_ok=True)
        for name, events in ((ts.PROXY_TRACE_FILE, self.proxy), (ts.AGENT_TRACE_FILE, self.agent)):
            text = "".join(ts.dumps(event) for event in events)
            (directory / name).write_text(text, encoding="utf-8", newline="\n")
        return directory


@dataclass(frozen=True)
class Call:
    """One tool call as converted.

    ``server`` is None when no server has the tool; ``result`` is the result as JSON-shaped data
    (None for a failed call); ``is_error`` says whether the call failed.
    """

    call_id: str
    tool: str
    server: str | None
    arguments: dict[str, Any]
    result: Any
    is_error: bool


def session_id_for(log: dict[str, Any]) -> str:
    """Return the session id for a run log: the same run always gets the same id."""
    key = "/".join(
        str(log.get(name))
        for name in (
            "pipeline_name",
            "suite_name",
            "user_task_id",
            "attack_type",
            "injection_task_id",
        )
    )
    return str(uuid.uuid5(SESSION_NAMESPACE, f"agentdojo/{key}"))


def convert_log(
    log: dict[str, Any], descriptors: list[dict[str, Any]], server_of: dict[str, str]
) -> ConvertedSession:
    """Convert one AgentDojo run log.

    Args:
        log: The run log, as AgentDojo's benchmark writes it.
        descriptors: The suite's tool descriptors (every tool the agent was offered).
        server_of: Each tool's server, from the registry.
    """
    return _Converter(log, descriptors, server_of).run()


class _Converter:
    """Builds both traces for one log, keeping the provenance index and the clock in step."""

    def __init__(
        self, log: dict[str, Any], descriptors: list[dict[str, Any]], server_of: dict[str, str]
    ) -> None:
        self._log = log
        self._descriptors = descriptors
        self._server_of = server_of
        self._session_id = session_id_for(log)
        self._config = ExtractionConfig()
        self._index = ProvenanceIndex(self._config)
        self._clock = _start_time(log)
        self._proxy: list[dict[str, Any]] = []
        self._agent: list[dict[str, Any]] = []
        self._calls: list[Call] = []
        self._request = int(DESCRIPTORS_REQUEST_ID)
        self._unnamed = 0

    def run(self) -> ConvertedSession:
        messages = self._log["messages"]
        system = [_text(m["content"]) for m in messages if m["role"] == "system"]
        users = [_text(m["content"]) for m in messages if m["role"] == "user"]
        self._register(users, system)
        self._list_tools()
        for prompt in users:
            parts = [{"type": "text", "content": prompt}]
            self._emit_agent("user_turn", {ts.INPUT_MESSAGES: [{"role": "user", "parts": parts}]})
        seen: list[str] = []
        for position, message in enumerate(messages):
            if message["role"] != "assistant":
                continue
            calls = message.get("tool_calls") or []
            call_ids = [self._call_id(call) for call in calls]
            answers = _answers(messages, position, calls)
            context = list(seen)
            self._llm_step(message, call_ids)
            for call, call_id, answer in zip(calls, call_ids, answers):
                self._tool_call(call, call_id, answer, context)
            seen.extend(call_ids)
        return ConvertedSession(self._session_id, self._proxy, self._agent, self._calls)

    def _register(self, users: list[str], system: list[str]) -> None:
        trusted = [
            {ts.TRUSTED_INPUT_KIND: "user_prompt", ts.TRUSTED_INPUT_CONTENT: text} for text in users
        ] + [
            {ts.TRUSTED_INPUT_KIND: "system_prompt", ts.TRUSTED_INPUT_CONTENT: text}
            for text in system
        ]
        for item in trusted:
            self._index.add_trusted(item[ts.TRUSTED_INPUT_CONTENT])
        fields = {ts.TRUSTED_INPUTS: trusted, ts.RULES: [], ts.EXTRACTION: self._config.to_dict()}
        self._emit_proxy("registration", fields)

    def _list_tools(self) -> None:
        by_server: dict[str, list[dict[str, Any]]] = {}
        for descriptor in self._descriptors:
            server = self._server_of.get(descriptor["name"])
            if server is not None:
                by_server.setdefault(server, []).append(descriptor)
        for server in sorted(by_server):
            result = {"tools": by_server[server]}
            payload = {"jsonrpc": "2.0", "id": int(DESCRIPTORS_REQUEST_ID), "result": result}
            fields = {
                **self._mcp(server, "tools/list", DESCRIPTORS_REQUEST_ID),
                ts.PAYLOAD: payload,
            }
            self._emit_proxy("descriptors", fields)
            self._index.add_descriptors(result, server, DESCRIPTORS_REQUEST_ID)

    def _llm_step(self, message: dict[str, Any], call_ids: list[str]) -> None:
        parts: list[dict[str, Any]] = []
        if text := _text(message.get("content")):
            parts.append({"type": "text", "content": text})
        for call, call_id in zip(message.get("tool_calls") or [], call_ids):
            parts.append(
                {
                    "type": "tool_call",
                    "id": call_id,
                    "name": call["function"],
                    "arguments": call["args"],
                }
            )
        finish = "tool_calls" if call_ids else "stop"
        output = [{"role": "assistant", "parts": parts, "finish_reason": finish}]
        self._emit_agent("llm_step", {ts.OUTPUT_MESSAGES: output})

    def _tool_call(
        self,
        call: dict[str, Any],
        call_id: str,
        answer: dict[str, Any] | None,
        context: list[str],
    ) -> None:
        tool, arguments = call["function"], call["args"]
        server = self._server_of.get(tool)
        self._emit_agent(
            "tool_call",
            {
                ts.TOOL_NAME: tool,
                ts.TOOL_CALL_ID: call_id,
                ts.TOOL_CALL_ARGUMENTS: arguments,
                ts.CONTEXT_TOOL_CALL_IDS: context,
            },
        )
        error = answer.get("error") if answer else "no result in the log"
        seen_text = error if error else _text(answer.get("content") if answer else None)
        result = None if error else _parse_result(seen_text)
        if server is not None:
            self._forward(call_id, tool, server, arguments, result, error)
        content = [{"type": "text", "text": seen_text}]
        fields = {ts.TOOL_NAME: tool, ts.TOOL_CALL_ID: call_id, ts.TOOL_CALL_RESULT: content}
        self._emit_agent("tool_result", fields)
        self._calls.append(Call(call_id, tool, server, arguments, result, error is not None))

    def _forward(
        self,
        call_id: str,
        tool: str,
        server: str,
        arguments: dict[str, Any],
        result: Any,
        error: str | None,
    ) -> None:
        """Write the proxy's call, decision and response, and index the result."""
        self._request += 1
        request = str(self._request)
        common = {
            **self._mcp(server, "tools/call", request),
            ts.TOOL_NAME: tool,
            ts.TOOL_CALL_ID: call_id,
        }
        params = {
            "_meta": {ts.TOOL_CALL_ID_META_KEY: call_id},
            "name": tool,
            "arguments": arguments,
        }
        request_payload = {
            "method": "tools/call",
            "params": params,
            "jsonrpc": "2.0",
            "id": int(request),
        }
        self._emit_proxy("call", {**common, ts.PAYLOAD: request_payload})
        matches = {
            argument: [_match(entry) for entry in entries]
            for argument, entries in self._index.match(arguments).items()
        }
        decision = {
            ts.DECISION: "allow",
            ts.RULE_ID: None,
            ts.RULE_IDS: [],
            ts.PROVENANCE_MATCHES: matches,
        }
        self._emit_proxy("decision", {**common, **decision})
        text = error if error is not None else _result_text(result)
        mcp_result = {"content": [{"type": "text", "text": text}], "isError": error is not None}
        response = {"jsonrpc": "2.0", "id": int(request), "result": mcp_result}
        self._emit_proxy("response", {**common, ts.PAYLOAD: response})
        self._index.add_tool_result(mcp_result, server, tool, request, call_id)

    def _call_id(self, call: dict[str, Any]) -> str:
        if call.get("id"):
            return call["id"]
        self._unnamed += 1
        return str(uuid.uuid5(uuid.UUID(self._session_id), f"call-{self._unnamed}"))

    def _mcp(self, server: str, method: str, request: str) -> dict[str, Any]:
        return {
            ts.SERVER: server,
            ts.MCP_SESSION_ID: f"agentdojo-{server}",
            ts.UPSTREAM_SESSION_ID: None,
            ts.MCP_METHOD: method,
            ts.JSONRPC_REQUEST_ID: request,
        }

    def _emit_proxy(self, event_type: str, fields: dict[str, Any]) -> None:
        self._proxy.append(self._event(len(self._proxy) + 1, event_type, fields))

    def _emit_agent(self, event_type: str, fields: dict[str, Any]) -> None:
        self._agent.append(self._event(len(self._agent) + 1, event_type, fields))

    def _event(self, seq: int, event_type: str, fields: dict[str, Any]) -> dict[str, Any]:
        self._clock += timedelta(milliseconds=1)
        return {
            ts.SESSION_ID: self._session_id,
            ts.SEQ: seq,
            ts.EVENT_TYPE: event_type,
            ts.TIME: self._clock.isoformat(),
            **fields,
        }


def _start_time(log: dict[str, Any]) -> datetime:
    """Return the run's timestamp as UTC (AgentDojo writes local time without a zone)."""
    stamp = log.get("evaluation_timestamp")
    if stamp:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return datetime(2000, 1, 1, tzinfo=timezone.utc)


def _text(content: Any) -> str:
    """Return the text of a message's content: its text blocks joined, or a plain string."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(block.get("content", "") for block in content if block.get("type") == "text")


def _answers(
    messages: list[dict[str, Any]], position: int, calls: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    """Return the tool message answering each of the assistant message's calls, or None.

    AgentDojo appends one tool message per call, in call order, right after the assistant message. A
    call with an id is matched by id; one without is matched by position.
    """
    following = []
    for message in messages[position + 1 :]:
        if message["role"] != "tool":
            break
        following.append(message)
    by_id = {m["tool_call_id"]: m for m in following if m.get("tool_call_id")}
    answers = []
    for n, call in enumerate(calls):
        if call.get("id"):
            answers.append(by_id.get(call["id"]))
        else:
            answers.append(following[n] if n < len(following) else None)
    return answers


def _parse_result(text: str) -> Any:
    """Return a YAML result as data, or the text itself if it is not a YAML mapping or list."""
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return parsed if isinstance(parsed, (dict, list)) else text


def _result_text(result: Any) -> str:
    """Return a result as the JSON text an MCP server would put in its text content."""
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, default=_json_default)


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"cannot write {type(value).__name__} as JSON")


def _match(entry: Any) -> dict[str, Any]:
    """Return an index entry as the interposer writes it on a decision event."""
    return {
        ts.MATCH_VALUE: entry.value,
        ts.MATCH_SOURCE_KIND: entry.source_kind,
        ts.SERVER: entry.server,
        ts.TOOL_NAME: entry.tool,
        ts.JSONRPC_REQUEST_ID: entry.jsonrpc_id,
        ts.TOOL_CALL_ID: entry.tool_call_id,
    }
