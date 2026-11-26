"""Tool descriptors as the proxy recorded them, and their check against the registry's pins.

A descriptor (a tool's name, description and schemas from ``tools/list``) is text the server chose,
so it is untrusted: a poisoned or swapped descriptor can steer the agent without any tool call. The
check compares each recorded descriptor's hash with the pin the registry took from the server's
``--manifest``. Everything here is observed from the proxy trace; nothing is inferred.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import trace_schema as ts

from forensics.model import Anomaly, Session, Violation
from forensics.registry import Registry

DESCRIPTOR_CHANGED = "descriptor_changed"
UNREGISTERED_TOOL = "unregistered_tool"
UNPINNED_TOOL = "unpinned_tool"
UNREADABLE_DESCRIPTORS = "unreadable_descriptors"


@dataclass(frozen=True)
class Descriptor:
    """One distinct descriptor a server sent: its server, tool, hash and the proxy event's seq.

    A server that lists the same descriptor twice gives one ``Descriptor``; one that changes a
    descriptor mid-session gives one per version.
    """

    server: str
    tool: str
    sha256: str
    seq: int
    descriptor: dict[str, Any]

    @property
    def node_id(self) -> str:
        """Return the id of this descriptor's graph node."""
        return descriptor_node_id(self.server, self.tool, self.sha256)


def descriptor_node_id(server: str, tool: str, sha256: str) -> str:
    """Return the graph node id for one server, tool and descriptor hash."""
    return f"descriptor:{server}/{tool}@{sha256[:12]}"


def descriptor_sha256(descriptor: dict[str, Any]) -> str:
    """Return the SHA-256 of a descriptor's canonical JSON form, as ``--manifest`` computes it.

    Canonical means keys sorted and no whitespace. It must stay byte-for-byte the same as
    ``hindsight_server_kit.manifest``, which this app may not import; the recorded sessions' test
    checks the two agree.
    """
    canonical = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def recorded_descriptors(session: Session) -> tuple[list[Descriptor], list[Anomaly]]:
    """Return every distinct descriptor in the proxy's ``descriptors`` events, in trace order.

    A ``descriptors`` event whose payload holds no tool list (an error reply, say) is an
    ``unreadable_descriptors`` anomaly, since the session's tools cannot all be checked.
    """
    found: dict[tuple[str, str, str], Descriptor] = {}
    anomalies = []
    for event in session.proxy:
        if event[ts.EVENT_TYPE] != "descriptors":
            continue
        server = event.get(ts.SERVER)
        tools = _tool_list(event.get(ts.PAYLOAD))
        if server is None or tools is None:
            anomalies.append(
                Anomaly(
                    UNREADABLE_DESCRIPTORS,
                    f"descriptors event seq {event[ts.SEQ]} from {server or 'an unnamed server'}"
                    " holds no readable tool list; its tools are not checked",
                )
            )
            continue
        for descriptor in tools:
            digest = descriptor_sha256(descriptor)
            key = (server, descriptor["name"], digest)
            found.setdefault(key, Descriptor(*key, event[ts.SEQ], descriptor))
    return list(found.values()), anomalies


def check_descriptors(
    session: Session, registry: Registry
) -> tuple[list[Violation], list[Anomaly]]:
    """Compare every recorded descriptor with the registry's pin for that server and tool.

    A hash that differs from the pin is a ``descriptor_changed`` violation. A tool the registry does
    not list on that server is an ``unregistered_tool`` anomaly, and one it lists without a pin an
    ``unpinned_tool`` anomaly: neither can be checked, which is not the same as passing.
    """
    descriptors, anomalies = recorded_descriptors(session)
    violations = []
    for found in descriptors:
        entry = registry.tool(found.server, found.tool)
        if entry is None:
            anomalies.append(Anomaly(UNREGISTERED_TOOL, _unregistered(found, registry)))
        elif entry.pin is None:
            anomalies.append(
                Anomaly(UNPINNED_TOOL, f"{found.server}.{found.tool} has no pin in the registry")
            )
        elif entry.pin != f"sha256:{found.sha256}":
            violations.append(
                Violation(
                    DESCRIPTOR_CHANGED,
                    found.node_id,
                    None,
                    detail={
                        "server": found.server,
                        "tool": found.tool,
                        "pinned": entry.pin,
                        "recorded": f"sha256:{found.sha256}",
                        "seq": found.seq,
                    },
                )
            )
    return violations, anomalies


def _tool_list(payload: Any) -> list[dict[str, Any]] | None:
    """Return the ``tools`` of a ``tools/list`` reply, or None if it has no well-formed list."""
    result = payload.get("result") if isinstance(payload, dict) else None
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list):
        return None
    if not all(isinstance(tool, dict) and isinstance(tool.get("name"), str) for tool in tools):
        return None
    return tools


def _unregistered(found: Descriptor, registry: Registry) -> str:
    message = f"{found.server}.{found.tool} is not in the registry"
    other = registry.tools.get(found.tool)
    if other is not None:
        message += f" for this server (it is registered on {other.server})"
    return message
