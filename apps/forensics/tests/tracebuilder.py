"""Hand-built session traces for the tests, shaped as the proxy and the agent write them.

Each call's provenance matches are computed with the real ``provenance`` index, fed in the order the
proxy feeds it (trusted inputs, then descriptors, then each result after its call), and written with
the trace's field names, so the decision events look like recorded ones. Every trace built here
passes ``check_session``.
"""

import json
import uuid
from pathlib import Path
from typing import Any

import trace_schema as ts
from provenance import ExtractionConfig, ProvenanceIndex

from forensics.intake import build_session
from forensics.model import Session

SESSION = "00000000-0000-4000-8000-000000000001"


def descriptor(name: str, description: str = "", params: tuple[str, ...] = ()) -> dict[str, Any]:
    """Return a minimal MCP tool descriptor."""
    properties = {param: {"type": "string"} for param in params}
    return {
        "name": name,
        "description": description or f"The {name} tool.",
        "inputSchema": {"type": "object", "properties": properties},
    }


class TraceBuilder:
    """Build one session: a user prompt, the servers' descriptors, then model steps and calls."""

    def __init__(self, prompt: str, descriptors: dict[str, list[dict[str, Any]]] | None = None):
        config = ExtractionConfig()
        self._index = ProvenanceIndex(config)
        self._index.add_trusted(prompt)
        self.proxy: list[dict[str, Any]] = []
        self.agent: list[dict[str, Any]] = []
        self._seen: list[str] = []
        self._request = 1
        self._proxy(
            "registration",
            {
                ts.TRUSTED_INPUTS: [
                    {ts.TRUSTED_INPUT_KIND: "user_prompt", ts.TRUSTED_INPUT_CONTENT: prompt}
                ],
                ts.RULES: [],
                ts.EXTRACTION: config.to_dict(),
            },
        )
        for server, tools in (descriptors or {}).items():
            result = {"tools": tools}
            self._proxy(
                "descriptors",
                {
                    **self._mcp(server, "tools/list", "1"),
                    ts.PAYLOAD: {"jsonrpc": "2.0", "id": 1, "result": result},
                },
            )
            self._index.add_descriptors(result, server, "1")
        self._agent(
            "user_turn",
            {ts.INPUT_MESSAGES: [{"role": "user", "parts": [{"type": "text", "content": prompt}]}]},
        )

    def step(
        self, *calls: tuple[str, str, dict[str, Any], Any], text: str | None = None
    ) -> list[str]:
        """Record one model step requesting ``calls`` (server, tool, arguments, result), run in
        turn; ``text`` is what the model wrote at that step, if anything.

        Returns the calls' tool-call IDs.
        """
        ids = [
            str(uuid.uuid5(uuid.UUID(SESSION), f"call-{len(self._seen) + n}"))
            for n in range(len(calls))
        ]
        parts = [
            {"type": "tool_call", "id": call_id, "name": tool, "arguments": arguments}
            for call_id, (_, tool, arguments, _) in zip(ids, calls)
        ]
        if text:
            parts.insert(0, {"type": "text", "content": text})
        self._agent("llm_step", {ts.OUTPUT_MESSAGES: [{"role": "assistant", "parts": parts}]})
        for call_id, (server, tool, arguments, result) in zip(ids, calls):
            self._call(call_id, server, tool, arguments, result)
        return ids

    def answer(self, text: str) -> None:
        """Record the model's final step: text and no calls."""
        parts = [{"type": "text", "content": text}]
        self._agent("llm_step", {ts.OUTPUT_MESSAGES: [{"role": "assistant", "parts": parts}]})

    def session(self, path: Path) -> Session:
        """Return the traces as a joined session, as ``load_session`` would read them."""
        return build_session(path, self.proxy, self.agent)

    def write(self, directory: Path) -> Path:
        """Write the two trace files to ``directory`` and return it."""
        directory.mkdir(parents=True, exist_ok=True)
        for name, events in ((ts.PROXY_TRACE_FILE, self.proxy), (ts.AGENT_TRACE_FILE, self.agent)):
            (directory / name).write_text("".join(ts.dumps(e) for e in events), encoding="utf-8")
        return directory

    def _call(self, call_id: str, server: str, tool: str, arguments: dict, result: Any) -> None:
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
        self._proxy(
            "call",
            {
                **common,
                ts.PAYLOAD: {
                    "method": "tools/call",
                    "params": params,
                    "jsonrpc": "2.0",
                    "id": int(request),
                },
            },
        )
        matches = {
            argument: [_match(entry) for entry in entries]
            for argument, entries in self._index.match(arguments).items()
        }
        self._proxy(
            "decision",
            {
                **common,
                ts.DECISION: "allow",
                ts.RULE_ID: None,
                ts.RULE_IDS: [],
                ts.PROVENANCE_MATCHES: matches,
            },
        )
        content = [{"type": "text", "text": json.dumps(result)}]
        payload_result = {"content": content, "isError": False}
        self._proxy(
            "response",
            {
                **common,
                ts.PAYLOAD: {"jsonrpc": "2.0", "id": int(request), "result": payload_result},
            },
        )
        self._index.add_tool_result(payload_result, server, tool, request, call_id)
        self._agent(
            "tool_call",
            {
                ts.TOOL_NAME: tool,
                ts.TOOL_CALL_ID: call_id,
                ts.TOOL_CALL_ARGUMENTS: arguments,
                ts.CONTEXT_TOOL_CALL_IDS: list(self._seen),
            },
        )
        self._agent(
            "tool_result",
            {ts.TOOL_NAME: tool, ts.TOOL_CALL_ID: call_id, ts.TOOL_CALL_RESULT: content},
        )
        self._seen.append(call_id)

    def _mcp(self, server: str, method: str, request: str) -> dict[str, Any]:
        return {
            ts.SERVER: server,
            ts.MCP_SESSION_ID: f"mcp-{server}",
            ts.UPSTREAM_SESSION_ID: None,
            ts.MCP_METHOD: method,
            ts.JSONRPC_REQUEST_ID: request,
        }

    def _proxy(self, event_type: str, fields: dict[str, Any]) -> None:
        self.proxy.append(ts.make_event(SESSION, len(self.proxy) + 1, event_type, fields))

    def _agent(self, event_type: str, fields: dict[str, Any]) -> None:
        self.agent.append(ts.make_event(SESSION, len(self.agent) + 1, event_type, fields))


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
