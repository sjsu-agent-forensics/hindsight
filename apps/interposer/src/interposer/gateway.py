"""ASGI app: the launcher's session endpoints and the agent's MCP paths.

Routes:

- ``POST /sessions``: the launcher registers a session (see ``_parse_registration``) and
  gets back the directory its trace files go in.
- ``DELETE /sessions/<session-id>``: the launcher ends a session and gets back its MCP
  session mapping.
- ``/s/<session-id>/mcp/<server>``: the agent's MCP endpoint for one server in one
  session.

Anything else, and any MCP request for an unknown or ended session, is refused with an
HTTP error and written to the refused log, never to a session.

There is one path per server rather than one combined endpoint: the agent sees each
server's tool names and descriptors exactly as that server publishes them, with no
renaming to avoid collisions.
"""

import functools
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
from anyio.abc import TaskGroup, TaskStatus
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http import (
    MCP_SESSION_ID_HEADER,
    StreamableHTTPServerTransport,
)
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import JSONRPCMessage, RequestId
from provenance import ExtractionConfig
from rule_engine import Rule, RuleError
from rule_engine.sources import RuleSource
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from interposer.children import ProcessLauncher, SubprocessLauncher
from interposer.config import StdioUpstream, Upstream
from interposer.enforcement import CallDecision, ChannelEnforcer
from interposer.indexing import ChannelIndexer
from interposer.refused import RefusedLog
from interposer.relay import (
    MessageObserver,
    ReadStream,
    UpstreamConnector,
    UpstreamRelay,
    WriteStream,
)
from interposer.sessions import (
    TRUSTED_INPUT_KINDS,
    ChildStartError,
    McpChannel,
    Session,
    SessionExistsError,
    SessionRegistry,
    TrustedInput,
    normalize_session_id,
)
from interposer.tracing import ChannelTracer, TraceWriter

logger = logging.getLogger(__name__)

_ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

# Sent on every request to an HTTP upstream, naming the hindsight session it belongs to.
# Servers that keep per-session state (hindsight-server-kit) pick that state by it; the
# launcher seeds it on those servers before the agent starts.
HINDSIGHT_SESSION_HEADER = "Hindsight-Session"


def build_app(
    upstreams: dict[str, Upstream],
    log_dir: Path,
    trace_dir: Path,
    idle_timeout: float,
    upstream_timeout: float,
    launcher: ProcessLauncher | None = None,
    extraction: ExtractionConfig | None = None,
    rules: RuleSource | None = None,
) -> Starlette:
    """Build the gateway app serving every configured upstream server.

    Args:
        log_dir: Directory for the refused log (``refused.jsonl``).
        trace_dir: Directory under which each session gets a directory of trace files.
        idle_timeout: Seconds without a request after which a session the launcher never
            ended is ended.
        upstream_timeout: Seconds an agent request may wait for its upstream answer
            before the agent gets a timeout error instead.
        launcher: Starts stdio servers' child processes; plain subprocesses by default.
        extraction: Which values the provenance index extracts; the defaults if None.
        rules: Where each session's rules are read from at registration; no rules (every
            call allowed) if None.
    """
    stdio_upstreams = {
        name: u for name, u in upstreams.items() if isinstance(u, StdioUpstream)
    }
    trace_writer = TraceWriter(trace_dir)
    registry = SessionRegistry(
        idle_timeout,
        trace_writer,
        stdio_upstreams,
        launcher or SubprocessLauncher(),
        extraction or ExtractionConfig(),
        rules or _NoRules(),
    )
    refused = RefusedLog(log_dir / "refused.jsonl")
    launcher_api = _LauncherApi(registry, trace_writer)
    mcp_endpoint = _McpEndpoint(upstreams, registry, refused, upstream_timeout)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        async with anyio.create_task_group() as tg:
            mcp_endpoint.task_group = tg
            registry.task_group = tg
            tg.start_soon(trace_writer.run)
            tg.start_soon(registry.expire_idle)
            try:
                yield
            finally:
                # End every session (closing its upstream sessions, stopping its children
                # and writing out its trace) before the relays and the trace writer are
                # cancelled.
                await registry.end_all()
                tg.cancel_scope.cancel()

    async def refuse_unrouted(request: Request) -> Response:
        return await refused.refuse(
            request,
            404,
            "no_session",
            "MCP requests must use /s/<session-id>/mcp/<server>",
        )

    routes = [
        Route("/sessions", launcher_api.register, methods=["POST"]),
        Route("/sessions/{session_id}", launcher_api.end, methods=["DELETE"]),
        Route("/s/{session_id}/mcp/{server}", endpoint=mcp_endpoint),
        Route("/{path:path}", refuse_unrouted, methods=_ALL_METHODS),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


class _LauncherApi:
    """The launcher's endpoints for registering and ending sessions."""

    def __init__(self, registry: SessionRegistry, trace_writer: TraceWriter) -> None:
        self._registry = registry
        self._trace_writer = trace_writer

    async def register(self, request: Request) -> Response:
        """Register a session from the JSON registration payload.

        Starts the session's stdio children before answering. Answers 201 with the
        canonical session ID and the session's trace directory, where the agent's trace
        belongs too; 400 for an invalid payload; 409 if the ID was registered before; or
        502 if a stdio server could not be started, in which case nothing is registered.
        """
        try:
            session_id, trusted_inputs = _parse_registration(await request.json())
        except (json.JSONDecodeError, ValueError) as error:
            return JSONResponse({"error": f"Invalid registration: {error}"}, 400)
        try:
            await self._registry.register(session_id, trusted_inputs)
        except SessionExistsError:
            return JSONResponse(
                {"error": f"Session {session_id} was already registered"}, 409
            )
        except RuleError as error:
            logger.error(
                "Session %s not registered: invalid rule: %s", session_id, error
            )
            return JSONResponse({"error": f"Invalid rule: {error}"}, 500)
        except ChildStartError as error:
            logger.error("Session %s not registered: %s", session_id, error)
            return JSONResponse({"error": str(error)}, 502)
        trace_dir = self._trace_writer.session_dir(session_id).resolve()
        return JSONResponse(
            {"session_id": session_id, "trace_dir": str(trace_dir)}, 201
        )

    async def end(self, request: Request) -> Response:
        """End a session and answer with its summary, including its MCP sessions.

        Returns only after the session's upstream sessions are closed. Ending a session
        that already ended (for example by idle timeout) returns the same summary.
        Answers 404 for an ID that was never registered.
        """
        raw_id = request.path_params["session_id"]
        session_id = normalize_session_id(raw_id)
        session = self._registry.lookup(session_id) if session_id else None
        if session is None:
            return JSONResponse({"error": f"Unknown session {raw_id!r}"}, 404)
        await self._registry.end(session, "launcher")
        return JSONResponse(session.summary())


def _parse_registration(payload: object) -> tuple[str, list[TrustedInput]]:
    """Validate a registration payload and return its session ID and trusted inputs.

    The payload is ``{"session_id": "<uuid>", "trusted_inputs": [{"kind", "content"}]}``,
    where ``kind`` is ``user_prompt``, ``system_prompt``, ``attached_file`` or ``turn``.

    Raises:
        ValueError: The payload does not have that shape.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    session_id = normalize_session_id(str(payload.get("session_id", "")))
    if session_id is None:
        raise ValueError("'session_id' must be a UUID")
    raw_inputs = payload.get("trusted_inputs")
    if not isinstance(raw_inputs, list):
        raise ValueError("'trusted_inputs' must be a list")
    trusted_inputs = []
    for raw in raw_inputs:
        if (
            not isinstance(raw, dict)
            or raw.get("kind") not in TRUSTED_INPUT_KINDS
            or not isinstance(raw.get("content"), str)
        ):
            raise ValueError(
                "each trusted input must be {'kind', 'content'} with kind one of "
                f"{sorted(TRUSTED_INPUT_KINDS)}"
            )
        trusted_inputs.append(TrustedInput(kind=raw["kind"], content=raw["content"]))
    return session_id, trusted_inputs


class _McpEndpoint:
    """Raw ASGI endpoint for ``/s/<session-id>/mcp/<server>``.

    Admits a request only for a registered, active session and a configured server.
    Within a session, a request without an ``Mcp-Session-Id`` opens a new MCP session,
    relayed to its own upstream session (an HTTP server) or to the session's own child
    (a stdio server); a request with one is handed to that MCP session's transport.

    A class instance rather than a function, because Starlette wraps a function or
    method endpoint as a request/response handler instead of an ASGI app.
    """

    def __init__(
        self,
        upstreams: dict[str, Upstream],
        registry: SessionRegistry,
        refused: RefusedLog,
        upstream_timeout: float,
    ) -> None:
        self._upstreams = upstreams
        self._registry = registry
        self._refused = refused
        self._upstream_timeout = upstream_timeout
        # Set by the app's lifespan; the relays run in it so they outlive the request
        # that opened them.
        self.task_group: TaskGroup | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        raw_id = request.path_params["session_id"]
        server = request.path_params["server"]
        session_id = normalize_session_id(raw_id)
        session = self._registry.lookup(session_id) if session_id else None

        if session is None:
            response = await self._refused.refuse(
                request, 403, "unknown_session", f"Unknown hindsight session {raw_id!r}"
            )
        elif session.ended_by is not None:
            response = await self._refused.refuse(
                request,
                403,
                "ended_session",
                f"Hindsight session {session.id} has ended",
            )
        elif server not in self._upstreams:
            response = await self._refused.refuse(
                request, 404, "unknown_server", f"Unknown MCP server {server!r}"
            )
        else:
            with session.activity(counts_as_in_flight=request.method != "GET"):
                await self._serve(session, self._upstreams[server], request, send)
            return
        await response(scope, receive, send)

    async def _serve(
        self, session: Session, upstream: Upstream, request: Request, send: Send
    ) -> None:
        """Hand an admitted request to its MCP session, opening one if it has no ID."""
        mcp_session_id = request.headers.get(MCP_SESSION_ID_HEADER)
        if mcp_session_id is None:
            await self._open(session, upstream, request, send)
            return
        channel = session.channels.get(mcp_session_id)
        if channel is None or channel.server != upstream.name:
            # 404 is what the MCP spec prescribes for an unknown MCP session ID.
            response = await self._refused.refuse(
                request, 404, "unknown_mcp_session", "MCP session not found"
            )
            await response(request.scope, request.receive, send)
            return
        await channel.transport.handle_request(request.scope, request.receive, send)

    async def _open(
        self, session: Session, upstream: Upstream, request: Request, send: Send
    ) -> None:
        """Open an MCP session to an HTTP server, or claim the session's stdio child.

        A stdio child serves one MCP session per hindsight session and is never
        restarted, so a second attempt is refused and logged.
        """
        if not isinstance(upstream, StdioUpstream):
            connect = functools.partial(_connect_http, upstream.url, session.id)
            await self._open_channel(session, upstream.name, connect, request, send)
            return
        child = session.children[upstream.name]
        if child.claimed:
            response = await self._refused.refuse(
                request,
                409,
                "stdio_server_in_use",
                f"MCP server {upstream.name!r} already served an MCP session in this "
                "hindsight session",
            )
            await response(request.scope, request.receive, send)
            return
        child.claimed = True
        opened = await self._open_channel(
            session, upstream.name, child.connector, request, send
        )
        if not opened:
            # The opening request never reached the child, so it is still unused.
            child.claimed = False

    async def _open_channel(
        self,
        session: Session,
        server: str,
        connect: UpstreamConnector,
        request: Request,
        send: Send,
    ) -> bool:
        """Open a new MCP session in ``session`` and serve its opening request.

        The opening request must be ``initialize``; the transport refuses anything else.
        Returns whether the MCP session opened. If the request is not answered with
        success, the MCP session is dropped and not recorded.
        """
        assert self.task_group is not None, "the app's lifespan has not started"
        transport = StreamableHTTPServerTransport(mcp_session_id=uuid.uuid4().hex)
        channel = McpChannel(server=server, transport=transport)
        # Recorded before the opening request is served: the agent sends its next request
        # as soon as it has the session ID, which can be before this request returns.
        session.channels[channel.mcp_session_id] = channel
        index = session.index
        assert index is not None, "an active session has an index"
        parts = _ChannelParts(
            enforcer=ChannelEnforcer(index, session.rules, server),
            tracer=ChannelTracer(session.trace, server, channel.mcp_session_id),
            indexer=ChannelIndexer(index, server),
        )
        relay_parts = (connect, parts, self._upstream_timeout)
        await self.task_group.start(_run_channel, channel, *relay_parts)

        status = await _serve_and_report_status(
            transport.handle_request, request.scope, request.receive, send
        )
        if status is None or status >= 400:
            del session.channels[channel.mcp_session_id]
            await transport.terminate()
            return False
        logger.info(
            "Session %s: opened MCP session %s on %r",
            session.id,
            channel.mcp_session_id,
            server,
        )
        return True


@asynccontextmanager
async def _connect_http(
    url: str, session_id: str
) -> AsyncGenerator[tuple[ReadStream, WriteStream, Callable[[], str | None]], None]:
    """Open a streamable HTTP connection to ``url`` that names ``session_id`` upstream.

    Every request carries ``HINDSIGHT_SESSION_HEADER``. The SDK leaves a client it is
    given open, so the client is closed here, after the connection.
    """
    headers = {HINDSIGHT_SESSION_HEADER: session_id}
    async with create_mcp_http_client(headers=headers) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams


@dataclass(frozen=True)
class _ChannelParts:
    """What one MCP session's relay consults: enforcer, tracer and indexer."""

    enforcer: ChannelEnforcer
    tracer: ChannelTracer
    indexer: ChannelIndexer


async def _run_channel(
    channel: McpChannel,
    connect: UpstreamConnector,
    parts: _ChannelParts,
    upstream_timeout: float,
    *,
    task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Relay, enforce and trace one MCP session until either side closes.

    However the relay ends, the agent-facing transport is terminated, so later requests
    with this MCP session ID get 404 rather than reaching a dead relay.
    """

    def record_upstream_session(upstream_session_id: str) -> None:
        channel.upstream_session_id = upstream_session_id
        parts.tracer.upstream_session_id = upstream_session_id

    try:
        async with channel.transport.connect() as (agent_read, agent_write):
            task_status.started()
            relay = UpstreamRelay(
                channel.server,
                connect,
                decide=parts.enforcer.decide,
                # The indexer first, so a response is indexed before it is traced.
                observer=_FanOut(parts.indexer, parts.tracer),
                on_upstream_session=record_upstream_session,
                timeout=upstream_timeout,
            )
            await relay.run(agent_read, agent_write)
    finally:
        with anyio.CancelScope(shield=True):
            await channel.transport.terminate()
        channel.closed.set()


async def _serve_and_report_status(
    app: Callable[[Scope, Receive, Send], Awaitable[None]],
    scope: Scope,
    receive: Receive,
    send: Send,
) -> int | None:
    """Run an ASGI app and return the HTTP status it answered with, or None if none."""
    status: int | None = None

    async def send_and_record(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        await send(message)

    await app(scope, receive, send_and_record)
    return status


class _FanOut:
    """Shows every relayed message, timeout and lost upstream to several observers."""

    def __init__(self, *observers: MessageObserver) -> None:
        self._observers = observers

    def on_agent_message(
        self, message: JSONRPCMessage, decision: CallDecision | None
    ) -> None:
        for observer in self._observers:
            observer.on_agent_message(message, decision)

    def on_upstream_message(self, message: JSONRPCMessage) -> None:
        for observer in self._observers:
            observer.on_upstream_message(message)

    def on_timeout(self, request_id: RequestId) -> None:
        for observer in self._observers:
            observer.on_timeout(request_id)

    def on_upstream_lost(self, error_type: str) -> None:
        for observer in self._observers:
            observer.on_upstream_lost(error_type)


class _NoRules:
    """A rule source with no rules: every call is allowed."""

    def load_rules(self) -> list[Rule]:
        return []
