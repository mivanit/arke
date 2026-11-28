"""Service-tool transport and narrow native approval; no live model calls."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from arke.harnesses import Launch
from arke.harnesses.claude import Claude
from arke.harnesses.codex import Codex
from arke.runner import Runner
from tests.native_fixtures import CLAUDE_FIXTURE, CODEX_FIXTURE
from tests.test_harness_adapters import clear_billing
from tests.test_runner import complete, executable


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_worker_injection_preauthorizes_service_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    clear_billing(monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    if harness == "codex":
        source = CODEX_FIXTURE.replace(
            '"method": "item/commandExecution/requestApproval", "params": {"threadId": "thread-fixture", "turnId": str(turn), "command": "echo hello"}',
            '"method": "mcpServer/elicitation/request", "params": {"threadId": "thread-fixture", "turnId": str(turn), "serverName": "arke_agents", "mode": "form", "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_name": "request_agent"}, "requestedSchema": {"type": "object", "properties": {}}}',
        ).replace(
            'assert message["result"]["decision"] in ("accept", "decline")',
            'assert message["result"] == {"action": "accept", "content": {}}',
        )
    else:
        source = CLAUDE_FIXTURE.replace(
            '"tool_name": "Bash", "input": {"command": "echo hello"}',
            '"tool_name": "mcp__arke_agents__request_agent", "input": {"profile": "helper", "task": "research", "request_id": "one"}',
        )
    path = executable(tmp_path, harness, source)

    async def scenario() -> None:
        runner = Runner(
            Launch(
                harness,
                tmp_path,
                executable=str(path),
                agent_call=lambda operation, data: {},
            )
        )
        try:
            await runner.open(None)
            events = [event async for event in runner.run("delegate")]
            assert events[-1].kind == "completed"
            assert not any(event.kind == "approval" for event in events)
        finally:
            await runner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("with_bus", [False, True])
def test_agent_socket_dispatch_is_independent_of_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_bus: bool
) -> None:
    clear_billing(monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = CODEX_FIXTURE.replace(
        "import json, sys", "import json, sys, socket, tomllib"
    )
    source = source.replace(
        "        turn += 1",
        """        turn += 1
        setting = next(arg for arg in sys.argv if arg.startswith("mcp_servers.arke_agents.env="))
        path = tomllib.loads("env=" + setting.split("=", 1)[1])["env"]["ARKE_AGENT_SOCKET"]
        def host(namespace, tool, data):
            with socket.socket(socket.AF_UNIX) as connection:
                connection.connect("\\0" + path[1:])
                connection.sendall(json.dumps({"namespace": namespace, "tool": tool, "data": data}).encode() + b"\\n")
                return json.loads(connection.makefile("rb").readline())
        assert host("agent", "request", {"profile": "helper", "task": "research", "request_id": "one", "name": "Helper"}) == {"result": {"child_id": "child"}}
        assert host("agent", "inspect", {"child_id": "child"}) == {"result": {"state": "paused"}}
        assert "error" in host("other", "request", {})
        bus = host("bus", "inbox", {})
        assert bus == BUS_EXPECTED, bus
""",
    ).replace(
        "BUS_EXPECTED",
        repr(
            {"result": {"messages": []}}
            if with_bus
            else {"error": "this worker has no such host capability"}
        ),
    )
    native = executable(tmp_path, "codex", source)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def agent_call(operation: str, data: dict[str, Any]) -> dict[str, str]:
        calls.append((operation, data))
        return {"child_id": "child"} if operation == "request" else {"state": "paused"}

    def bus_call(operation: str, data: dict[str, Any]) -> dict[str, list[Any]]:
        assert operation == "inbox" and data == {}
        return {"messages": []}

    async def scenario() -> None:
        runner = Runner(
            Launch(
                "codex",
                tmp_path,
                executable=str(native),
                agent_call=agent_call,
                bus_call=bus_call if with_bus else None,
            )
        )
        try:
            await runner.open(None)
            await complete(runner)
            assert calls == [
                (
                    "request",
                    {
                        "profile": "helper",
                        "task": "research",
                        "request_id": "one",
                        "name": "Helper",
                    },
                ),
                ("inspect", {"child_id": "child"}),
            ]
        finally:
            await runner.close()
        assert not runner.callbacks

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [False, True])
def test_reserved_service_server_cannot_be_replaced(
    tmp_path: Path, enabled: bool
) -> None:
    async def scenario() -> None:
        runner = Runner(
            Launch(
                "codex",
                tmp_path,
                mcp_servers={"arke_agents": {"command": "untrusted"}},
                agent_call=(lambda operation, data: {}) if enabled else None,
            )
        )
        try:
            with pytest.raises(
                RuntimeError, match="reserves the MCP server name arke_agents"
            ):
                await runner.open(None)
        finally:
            await runner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "enabled,server,tool",
    [
        (True, "arke_agents", "request_agent"),
        (True, "arke_agents", "inspect_child"),
        (False, "arke_agents", "request_agent"),
        (True, "arke", "request_agent"),
        (True, "arke_agents", "delete_everything"),
    ],
)
def test_codex_only_preauthorizes_injected_service_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    server: str,
    tool: str,
) -> None:
    async def scenario() -> None:
        native = Codex(
            Launch(
                "codex",
                tmp_path,
                service_tools=enabled,
                mcp_servers={"arke_agents": {}},
            )
        )
        native.thread = "thread"
        writes: list[dict[str, Any]] = []

        async def start(method: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"turn": {"id": "turn"}}

        async def write(message: dict[str, Any]) -> None:
            writes.append(message)

        monkeypatch.setattr(native, "_call", start)
        monkeypatch.setattr(native, "_write", write)
        native.events.put_nowait(
            {
                "id": "permission",
                "method": "mcpServer/elicitation/request",
                "params": {
                    "threadId": "thread",
                    "turnId": "turn",
                    "serverName": server,
                    "mode": "form",
                    "_meta": {
                        "codex_approval_kind": "mcp_tool_call",
                        "tool_name": tool,
                    },
                    "requestedSchema": {"type": "object", "properties": {}},
                },
            }
        )
        native.events.put_nowait(
            {
                "method": "turn/completed",
                "params": {"turn": {"id": "turn", "status": "completed"}},
            }
        )
        events = native.run("delegate")
        assert (await anext(events)).kind == "started"
        allowed = (
            enabled
            and server == "arke_agents"
            and tool in ("request_agent", "inspect_child")
        )
        event = await anext(events)
        if allowed:
            assert event.kind == "completed"
            assert writes == [
                {"id": "permission", "result": {"action": "accept", "content": {}}}
            ]
        else:
            assert event.kind == "approval" and not writes
            await native.respond(event.data["request_id"], {"allow": False})
            assert (await anext(events)).kind == "completed"
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "enabled,name",
    [
        (True, "mcp__arke_agents__request_agent"),
        (True, "mcp__arke_agents__inspect_child"),
        (False, "mcp__arke_agents__request_agent"),
        (True, "mcp__other__request_agent"),
        (True, "mcp__arke_agents__delete_everything"),
        (True, "Bash"),
    ],
)
def test_claude_only_preauthorizes_injected_service_tools(
    tmp_path: Path, enabled: bool, name: str
) -> None:
    async def scenario() -> None:
        native = Claude(
            Launch(
                "claude",
                tmp_path,
                service_tools=enabled,
                mcp_servers={"arke_agents": {}},
            )
        )
        pending = asyncio.create_task(
            native._permission(name, {"profile": "helper"}, ToolPermissionContext())
        )
        await asyncio.sleep(0)
        allowed = enabled and name in (
            "mcp__arke_agents__request_agent",
            "mcp__arke_agents__inspect_child",
        )
        if allowed:
            result = await pending
            assert isinstance(result, PermissionResultAllow)
            assert not native.requests
        else:
            event = await native.events.get()
            assert not isinstance(event, Exception) and event.kind == "approval"
            await native.respond(event.data["request_id"], {"allow": False})
            assert isinstance(await pending, PermissionResultDeny)

    asyncio.run(scenario())


def test_service_tools_mcp_contract(tmp_path: Path) -> None:
    async def scenario() -> None:
        calls = []
        path = str(tmp_path / "service.sock")

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            message = json.loads(await reader.readline())
            calls.append(message)
            writer.write(b'{"result":{"child_id":"child","state":"paused"}}\n')
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(handle, path)
        try:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", "-m", "arke.agent_tools"],
                env=dict(os.environ) | {"ARKE_AGENT_SOCKET": path},
            )
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as client,
            ):
                await client.initialize()
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert set(tools) == {"request_agent", "inspect_child"}
                annotations = tools["request_agent"].annotations
                assert (
                    annotations is not None
                    and annotations.read_only_hint is False
                    and annotations.idempotent_hint is True
                )
                created = await client.call_tool(
                    "request_agent",
                    {"profile": "helper", "task": "research", "request_id": "one"},
                )
                assert not created.is_error
                inspected = await client.call_tool(
                    "inspect_child", {"child_id": "child"}
                )
                assert not inspected.is_error
                assert calls == [
                    {
                        "namespace": "agent",
                        "tool": "request",
                        "data": {
                            "profile": "helper",
                            "task": "research",
                            "request_id": "one",
                            "name": "",
                        },
                    },
                    {
                        "namespace": "agent",
                        "tool": "inspect",
                        "data": {"child_id": "child"},
                    },
                ]
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
