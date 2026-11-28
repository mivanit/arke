"""Narrow service tools for the worker that owns this private connection."""

from __future__ import annotations

import json
import os
import socket
from typing import Any

from .wire import MAX_FRAME, encode_frame


def call(socket_path: str, operation: str, data: dict[str, Any]) -> Any:
    """The supervisor supplies identity and authorization; neither comes from MCP."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        connection.connect(
            "\0" + socket_path[1:] if socket_path.startswith("@") else socket_path
        )
        connection.sendall(
            encode_frame({"namespace": "agent", "tool": operation, "data": data})
        )
        with connection.makefile("rb") as stream:
            line = stream.readline(MAX_FRAME + 1)
        if len(line) > MAX_FRAME:
            raise ValueError("service reply exceeds the worker protocol limit")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]


def main() -> None:
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    socket_path = os.environ["ARKE_AGENT_SOCKET"]
    server = MCPServer("arke_agents")

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True
        )
    )
    def request_agent(profile: str, task: str, request_id: str, name: str = "") -> Any:
        """Request a child agent using an allowed profile. Reuse request_id only for an identical retry. The service decides whether it starts or waits for owner approval. A returned child is already saved; retrying never starts or restores it again."""
        return call(
            socket_path,
            "request",
            {"profile": profile, "task": task, "request_id": request_id, "name": name},
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def inspect_child(child_id: str) -> Any:
        """Read the state and bounded latest completed reply of one of your children. This does not start work or wait for completion. Do not repeatedly poll an unfinished child."""
        return call(socket_path, "inspect", {"child_id": child_id})

    server.run()


if __name__ == "__main__":
    main()
