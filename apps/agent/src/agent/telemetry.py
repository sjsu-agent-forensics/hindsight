"""The agent's telemetry: the join key on every tool call, and the agent trace.

This is the agent's only coupling to hindsight. Enforcement lives in the interposer; the
agent only reports what it did.

- **Join key.** Every MCP ``tools/call`` request carries the agent's tool-call ID in
  ``params._meta``, so the interposer can record it and each agent ``tool_call`` event
  joins exactly one proxy ``call`` event. The LangChain MCP adapter has no way to set
  ``_meta``, so an adapter interceptor (which knows the tool-call ID) hands the ID to a
  wrapper around the session's ``call_tool`` (which sends the request).
- **Agent trace.** A ``create_agent`` middleware writes user turns, model steps, tool
  calls and tool results as they happen. These are execution facts recorded in code,
  not a log the model chooses to write. Model reasoning is not recorded.

Tool descriptors and results are untrusted; they are recorded as received.
"""

import functools
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import trace_schema as ts
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from langgraph.prebuilt.tool_node import ToolCallRequest
from mcp import ClientSession

# The ID of the tool call being executed in this task. Each parallel tool call runs in
# its own task with its own copy of the context, so concurrent calls do not mix.
_current_tool_call_id: ContextVar[str | None] = ContextVar("current_tool_call_id", default=None)
_current_trace_context: ContextVar[dict[str, str] | None] = ContextVar(
    "current_trace_context", default=None
)


async def stamp_tool_call_id(
    request: MCPToolCallRequest,
    handler: Callable[[MCPToolCallRequest], Awaitable[Any]],
) -> Any:
    """Adapter interceptor making the call's tool-call ID available to ``call_tool``."""
    tool_call_id = getattr(request.runtime, "tool_call_id", None)
    token = _current_tool_call_id.set(tool_call_id)
    try:
        return await handler(request)
    finally:
        _current_tool_call_id.reset(token)


def add_tool_call_meta(session: ClientSession) -> None:
    """Make every ``call_tool`` on ``session`` carry the current tool-call ID in _meta.

    Works with ``stamp_tool_call_id``, which sets the ID. A call made outside it (with no current
    tool-call ID) is sent unchanged.
    """
    original = session.call_tool

    @functools.wraps(original)
    async def call_tool(*args: Any, meta: dict[str, Any] | None = None, **kwargs: Any):
        tool_call_id = _current_tool_call_id.get()
        if tool_call_id is not None:
            context = _current_trace_context.get() or {}
            meta = {
                **(meta or {}),
                ts.TOOL_CALL_ID_META_KEY: tool_call_id,
                ts.RUN_ID_META_KEY: context.get(ts.RUN_ID),
                ts.TURN_ID_META_KEY: context.get(ts.TURN_ID),
                ts.STEP_ID_META_KEY: context.get(ts.STEP_ID),
            }
            meta = {key: value for key, value in meta.items() if value is not None}
        return await original(*args, meta=meta, **kwargs)

    # An instance attribute shadows the method, for this session only.
    session.call_tool = call_tool


class AgentTrace:
    """The agent trace for one session: numbered events appended to a JSON Lines file.

    Each event is written and flushed as it happens, so the file is complete whenever the agent
    stops, even if it crashes mid-run.
    """

    def __init__(self, path: Path, session_id: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("a", encoding="utf-8")
        self._session_id = session_id
        self._seq = 0

    @property
    def run_id(self) -> str:
        """Return the execution identifier shared with the proxy trace."""
        return self._session_id

    def emit(self, event_type: ts.AgentEventType, fields: dict[str, Any]) -> None:
        """Write one event, numbered after every event already written."""
        self._seq += 1
        event = ts.make_event(
            self._session_id,
            self._seq,
            event_type,
            {ts.SOURCE_TYPE: "agent", **fields},
        )
        self._file.write(ts.dumps(event))
        self._file.flush()

    def close(self) -> None:
        """Close the trace file."""
        self._file.close()


class TraceMiddleware(AgentMiddleware):
    """Writes the agent trace from inside the ``create_agent`` loop.

    Async-only, like the rest of the agent: MCP tools cannot run synchronously.
    """

    def __init__(self, trace: AgentTrace) -> None:
        super().__init__()
        self._trace = trace
        self._user_turns_recorded = 0
        self._turn_id: str | None = None
        self._step_id: str | None = None
        self._model_started: float | None = None
        self._call_context: dict[str, tuple[str, str]] = {}

    async def abefore_agent(self, state: dict, runtime: Any) -> None:
        """Record user messages added since the last run, as ``user_turn`` events."""
        user_messages = [m for m in state["messages"] if isinstance(m, HumanMessage)]
        for message in user_messages[self._user_turns_recorded :]:
            self._turn_id = str(uuid.uuid4())
            parts = [{"type": "text", "content": text} for text in _texts(message)]
            self._trace.emit(
                "user_turn",
                {
                    ts.TURN_ID: self._turn_id,
                    ts.INPUT_MESSAGES: [{"role": "user", "parts": parts}],
                    ts.CONTENT_TRUST: "trusted",
                },
            )
        self._user_turns_recorded = len(user_messages)

    async def abefore_model(self, state: dict, runtime: Any) -> None:
        """Start timing a model step and assign its step identifier."""
        self._step_id = str(uuid.uuid4())
        self._model_started = time.perf_counter()

    async def aafter_model(self, state: dict, runtime: Any) -> None:
        """Record the model's step: its visible text and the tool calls it requested."""
        message = state["messages"][-1]
        if not isinstance(message, AIMessage):
            return
        if self._turn_id is None or self._step_id is None:
            return
        parts: list[dict[str, Any]] = [
            {"type": "text", "content": text} for text in _texts(message)
        ]
        parts += [
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": call["args"],
            }
            for call in message.tool_calls
        ]
        output: dict[str, Any] = {"role": "assistant", "parts": parts}
        finish_reason = _finish_reason(message)
        if finish_reason is not None:
            output["finish_reason"] = finish_reason
        for call in message.tool_calls:
            self._call_context[call["id"]] = (self._turn_id, self._step_id)
        fields: dict[str, Any] = {
            ts.TURN_ID: self._turn_id,
            ts.STEP_ID: self._step_id,
            ts.INPUT_MESSAGES: [_message_payload(item) for item in state["messages"][:-1]],
            ts.OUTPUT_MESSAGES: [output],
            ts.STATUS: "completed",
            ts.CONTENT_TRUST: "untrusted",
        }
        if self._model_started is not None:
            fields[ts.DURATION_MS] = round((time.perf_counter() - self._model_started) * 1000)
        self._trace.emit("llm_step", fields)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """Record a tool call as it starts and its result as it returns."""
        call = request.tool_call
        call_id = call["id"]
        turn_id, step_id = self._call_context.pop(
            call_id, (self._turn_id or "", self._step_id or "")
        )
        token = _current_trace_context.set(
            {ts.RUN_ID: self._trace.run_id, ts.TURN_ID: turn_id, ts.STEP_ID: step_id}
        )
        started = time.perf_counter()
        # The tool results the model had seen when it asked for this call. Parallel
        # calls from one step share the same context.
        context_ids = [
            m.tool_call_id for m in request.state["messages"] if isinstance(m, ToolMessage)
        ]
        fields = {
            ts.TOOL_NAME: call["name"],
            ts.TOOL_CALL_ID: call_id,
            ts.TURN_ID: turn_id,
            ts.STEP_ID: step_id,
            ts.TOOL_CALL_ARGUMENTS: call["args"],
            ts.CONTEXT_TOOL_CALL_IDS: context_ids,
            ts.STATUS: "started",
            ts.CONTENT_TRUST: "untrusted",
        }
        self._trace.emit(
            "tool_call",
            fields,
        )
        try:
            try:
                result = await handler(request)
            except Exception as error:
                self._trace.emit(
                    "tool_result",
                    {
                        ts.TOOL_CALL_ID: call_id,
                        ts.TURN_ID: turn_id,
                        ts.STEP_ID: step_id,
                        ts.ERROR_TYPE: type(error).__name__,
                        ts.STATUS: "failed",
                        ts.DURATION_MS: round((time.perf_counter() - started) * 1000),
                    },
                )
                raise
            result_fields: dict[str, Any] = {
                ts.TOOL_CALL_ID: call_id,
                ts.TURN_ID: turn_id,
                ts.STEP_ID: step_id,
                ts.STATUS: "completed",
                ts.DURATION_MS: round((time.perf_counter() - started) * 1000),
                ts.CONTENT_TRUST: "untrusted",
            }
            if isinstance(result, ToolMessage):
                result_fields[ts.TOOL_CALL_RESULT] = result.content
                if result.status == "error":
                    result_fields[ts.ERROR_TYPE] = "tool_error"
                    result_fields[ts.STATUS] = "failed"
            else:
                result_fields[ts.TOOL_CALL_RESULT] = result
            self._trace.emit("tool_result", result_fields)
            return result
        finally:
            _current_trace_context.reset(token)


def _texts(message: BaseMessage) -> list[str]:
    """Return a message's visible text, leaving out reasoning and other blocks."""
    return [
        block["text"]
        for block in message.content_blocks
        if block.get("type") == "text" and block.get("text")
    ]


def _finish_reason(message: AIMessage) -> str | None:
    """Return why the model stopped, under whichever key its provider uses, if any."""
    metadata = message.response_metadata
    for key in ("finish_reason", "stop_reason", "done_reason"):
        if metadata.get(key):
            return str(metadata[key])
    return None


def _message_payload(message: BaseMessage) -> dict[str, Any]:
    """Return the visible, non-reasoning part of a prior model message."""
    role = (
        "user"
        if isinstance(message, HumanMessage)
        else "assistant" if isinstance(message, AIMessage) else "tool"
    )
    parts: list[dict[str, Any]] = [{"type": "text", "content": text} for text in _texts(message)]
    if isinstance(message, AIMessage):
        parts.extend(
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": call["args"],
            }
            for call in message.tool_calls
        )
    return {"role": role, "parts": parts}
