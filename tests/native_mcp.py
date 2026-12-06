"""Real CLIs -> stdio MCP -> production worker -> scoped dashboard bus, offline.

Only native initialization is replaced to select the loopback scripted provider.
The adapters' event/permission paths, worker and bus server are production code.
This module is copied into the offline deployment fixture, never the app image.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from arke.dashboard import Dashboard
from arke.delegation import Delegation
from arke.execution import ExecutionContext
from arke.harnesses import Adapter, Event, Launch
from arke.harnesses.base import Turn
from arke.harnesses.claude import Claude
from arke.harnesses.codex import Codex
from arke.runner import Runner
from arke.sessions import Conversations
from arke.webapp import create_app, service_lifespan
from arke.webconfig import WebConfig
from tests.native_execution import require_offline_container
from tests.scripted_model import ScriptedModel


class BusModel(ScriptedModel):
    def next_action(self, body: dict[str, Any]) -> dict[str, Any] | None:
        if len(self.requests) > 8:
            raise ValueError("unexpected extra MCP model request")
        results = tool_results(body)
        if "call_mcp_send" in results:
            return None
        tool, arguments = "arke_inbox", {}
        if "call_mcp_inbox" in results:
            nonce = re.search(
                r"MCP-NONCE: ([a-f0-9]{32})", json.dumps(results["call_mcp_inbox"])
            )
            assert nonce, "native model did not receive the MCP inbox result"
            tool, arguments = (
                "arke_send",
                {
                    "to": ["human"],
                    "text": "MCP echo: " + nonce[1],
                    "request_id": "native-mcp-reply",
                },
            )
        return self.tool_action(
            body, tool, arguments, "call_mcp_" + tool.removeprefix("arke_")
        )

    def tool_action(
        self, body: dict[str, Any], tool: str, arguments: dict[str, Any], call_id: str
    ) -> dict[str, Any]:
        call = {"id": call_id}
        if "messages" in body:
            name = next(
                (
                    t["name"]
                    for t in body["tools"]
                    if t.get("name", "").endswith("__" + tool)
                ),
                None,
            )
            if name is None:
                assert any(t.get("name") == "ToolSearch" for t in body["tools"]), (
                    f"Claude did not discover the {tool} MCP tool"
                )
                return {
                    "id": "discover_" + call_id,
                    "name": "ToolSearch",
                    "arguments": {
                        "query": "select:mcp__"
                        + (
                            "arke_agents"
                            if tool in ("request_agent", "inspect_child")
                            else "arke"
                        )
                        + "__"
                        + tool
                    },
                }
            self.actions.append(tool)
            return call | {"name": name, "arguments": arguments}
        self.actions.append(tool)
        return call | {
            "name": "exec",
            "namespace": "functions",
            "arguments": "const t = ALL_TOOLS.find(t => t.name.endsWith("
            + json.dumps("__" + tool)
            + ")); if (!t) throw new Error('Arke MCP tool missing'); text(await tools[t.name]("
            + json.dumps(arguments)
            + "));",
        }


async def worker(model_url: str) -> None:
    """Test-only initialization; no production auth escape hatch is introduced."""
    require_offline_container()
    from arke import worker as production

    class FixtureCodex(Codex):
        async def open(self, native_id: str | None) -> str:
            assert native_id is None
            home = Path(os.environ["CODEX_HOME"])
            home.mkdir(parents=True, exist_ok=True)
            text = (
                'model_provider="arke_fixture"\nweb_search="disabled"\n'
                '[model_providers.arke_fixture]\nname="Offline MCP test"\n'
                f'base_url="{model_url}/v1"\nwire_api="responses"\n'
                "requires_openai_auth=false\nrequest_max_retries=0\nstream_max_retries=0\n"
            )
            for name, settings in self.launch.mcp_servers.items():
                if name == "arke":
                    # Exercise asynchronous startup even on fast machines.
                    # Keep the worker's scoped socket environment unchanged.
                    settings = settings | {
                        "args": [
                            "-c",
                            "import time; time.sleep(1); from arke.bus_tools import main; main()",
                        ]
                    }
                text += f"\n[mcp_servers.{name}]\n"
                for key, value in settings.items():
                    encoded = (
                        "{"
                        + ", ".join(
                            f"{json.dumps(k)}={json.dumps(v)}" for k, v in value.items()
                        )
                        + "}"
                        if isinstance(value, dict)
                        else json.dumps(value)
                    )
                    text += f"{key}={encoded}\n"
            (home / "config.toml").write_text(text)
            # Keep native startup errors in this synthetic workspace. A missing
            # MCP tool otherwise reports only a later scripted-model failure.
            with (self.launch.cwd / "codex-stderr.log").open("wb") as stderr:
                self.process = await asyncio.create_subprocess_exec(
                    "codex",
                    "app-server",
                    "--listen",
                    "stdio://",
                    cwd=self.launch.cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=stderr,
                    limit=8 * 1024 * 1024,
                )
            self.reader = asyncio.create_task(self._read())
            await self._call(
                "initialize", {"clientInfo": {"name": "arke-ci", "version": "1"}}
            )
            await self._write({"method": "initialized"})
            result = await self._call(
                "thread/start",
                {
                    "cwd": str(self.launch.cwd),
                    "model": "gpt-6.1-sol",
                    "modelProvider": "arke_fixture",
                    "approvalPolicy": "untrusted",
                    "approvalsReviewer": "user",
                    "sandbox": "workspace-write",
                    "developerInstructions": self.launch.instructions,
                },
            )
            self.thread = result["thread"]["id"]
            await self._wait_for_mcp()
            return self.thread

    class FixtureClaude(Claude):
        async def open(self, native_id: str | None) -> None:
            assert native_id is None
            self.client = ClaudeSDKClient(
                options=ClaudeAgentOptions(
                    cli_path=shutil.which("claude"),
                    cwd=str(self.launch.cwd),
                    model="claude-sonnet-4-5-20250929",
                    system_prompt={
                        "type": "preset",
                        "preset": "claude_code",
                        "append": self.launch.instructions,
                    },
                    setting_sources=[],
                    settings=json.dumps({"disableAllHooks": True}),
                    extra_args={"strict-mcp-config": None},
                    mcp_servers=self.launch.mcp_servers,
                    permission_mode="default",
                    can_use_tool=self._permission,
                    env={
                        "ANTHROPIC_BASE_URL": model_url,
                        "ANTHROPIC_API_KEY": "test-unused",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    },
                )
            )
            await self.client.connect()

    def adapter(
        launch: Launch, *, external_sandbox: bool = False, service_tools: bool = False
    ) -> Adapter:
        return (
            FixtureCodex(launch, external_sandbox=True, service_tools=service_tools)
            if launch.harness == "codex"
            else FixtureClaude(launch, service_tools=service_tools)
        )

    with patch.object(production, "adapter", adapter):
        await production.serve()


async def check(root: Path, harness: str) -> None:
    require_offline_container()
    root.mkdir()
    workspace = root / "workspace"
    workspace.mkdir()
    bus_config = root / "bus.toml"
    bus_config.write_text(
        f"[server]\nstate_dir={json.dumps(str(root / 'bus'))}\ntranscript_roots=[]\n"
    )
    config = WebConfig(
        state=root / "state",
        profiles={"test": Launch(harness, workspace)},
        owner_key="a" * 43,
        bus_config=bus_config,
    )
    manager = Conversations(root / "state/conversations.sqlite3", config.profiles)
    dashboard = Dashboard(config, manager)
    runner: Runner | None = None
    model = BusModel()
    try:
        cid = manager.create("test")
        launch = await dashboard.prepare_launch(
            cid, config.profiles["test"], (context := ExecutionContext())
        )
        nonce = uuid.uuid4().hex
        agent = dashboard.bus.agents["managed-" + cid]
        dashboard.bus.send(
            "human", {"to": [agent["name"]], "text": "MCP-NONCE: " + nonce}
        )
        with model:

            class ProbeRunner(Runner):
                def command(self) -> list[str]:
                    # The whole acceptance probe is already inside the offline
                    # worker container. Only test initialization is substituted.
                    return [
                        sys.executable,
                        "-c",
                        "import runpy,sys; sys.path.insert(0, "
                        + repr(str(Path(__file__).resolve().parents[1]))
                        + "); sys.argv=['native-mcp', "
                        + repr(model.url)
                        + "]; runpy.run_module('tests.native_mcp', run_name='__main__')",
                    ]

            runner = ProbeRunner(launch, context)
            completed = False
            approvals = 0
            async with asyncio.timeout(120):
                await runner.open(None)
                async for event in runner.run(
                    "Read your Arke inbox and reply to the human."
                ):
                    if event.kind == "approval":
                        approvals += 1
                        await runner.respond(event.data["request_id"], {"allow": True})
                    if event.kind == "completed":
                        assert event.data["status"] == "completed", event
                        completed = True
            assert completed and model.actions == ["arke_inbox", "arke_send"], (
                model.diagnostics()
            )
            assert not model.errors, model.diagnostics()
            assert approvals >= 2, "MCP calls did not request owner approval"
            replies = [
                message
                for message in dashboard.bus.messages
                if message.get("text") == "MCP echo: " + nonce
            ]
            assert len(replies) == 1, "native MCP reply did not reach the bus"
            assert replies[0]["from"] == agent["name"], replies
    except BaseException:
        stderr = workspace / "codex-stderr.log"
        if stderr.exists():
            with stderr.open("rb") as log:
                log.seek(max(0, stderr.stat().st_size - 16384))
                print(log.read().decode(errors="replace"), file=sys.stderr)
        print(model.diagnostics(), file=sys.stderr)
        raise
    finally:
        if runner is not None:
            await runner.close()
        dashboard.begin_shutdown()
        await manager.close()
        await dashboard.stop()
    print(
        f"Passed {harness} native MCP discovery, inbox result and scoped bus reply.",
        flush=True,
    )


def tool_results(body: dict[str, Any]) -> dict[str, Any]:
    results = {}
    for item in body.get("messages", body.get("input", [])):
        if item.get("type") in ("function_call_output", "custom_tool_call_output"):
            results[item["call_id"]] = item.get("output")
        for block in (
            item.get("content", []) if isinstance(item.get("content"), list) else []
        ):
            if block.get("type") == "tool_result":
                results[block["tool_use_id"]] = block.get("content")
    return results


def child_result(value: Any) -> dict[str, Any]:
    """Read structured MCP output even when a native wrapper embeds JSON in text."""
    if isinstance(value, dict):
        if "parent_id" in value and "id" in value:
            return value
        values = value.values()
    elif isinstance(value, list):
        values = value
    elif isinstance(value, str):
        values = []
        for match in re.finditer(r"\{", value):
            try:
                parsed, _ = json.JSONDecoder().raw_decode(value[match.start() :])
                values.append(parsed)
            except ValueError:
                pass
    else:
        values = []
    for part in values:
        try:
            return child_result(part)
        except ValueError:
            pass
    raise ValueError("native model did not receive a child result")


class DelegationModel(BusModel):
    def __init__(self, nonce: str) -> None:
        super().__init__()
        self.nonce = nonce
        self.child: str | None = None
        self.finished = False

    def next_action(self, body: dict[str, Any]) -> dict[str, Any] | None:
        assert len(self.requests) <= 20, "unexpected delegation model requests"
        assert self.nonce in json.dumps(body), (
            "profile instructions did not reach model"
        )
        results = tool_results(body)
        task = {
            "profile": "child",
            "task": self.nonce,
            "request_id": "exact-retry",
            "name": self.nonce,
        }
        if "create_child" not in results:
            return self.tool_action(body, "request_agent", task, "create_child")
        first = child_result(results["create_child"])
        assert first["name"] == self.nonce
        self.child = first["id"]
        if "retry_child" not in results:
            return self.tool_action(body, "request_agent", task, "retry_child")
        assert child_result(results["retry_child"])["id"] == self.child
        if "inspect_child" not in results:
            return self.tool_action(
                body, "inspect_child", {"child_id": self.child}, "inspect_child"
            )
        assert child_result(results["inspect_child"])["id"] == self.child
        for call in ("deny_bus", "allow_bus"):
            if call not in results:
                return self.tool_action(
                    body,
                    "arke_send",
                    {"to": ["human"], "text": call + self.nonce, "request_id": call},
                    call,
                )
        self.finished = True
        return None


class InertChild:
    """Only the child execution is synthetic; Docker launch has separate coverage."""

    def __init__(self, launch: Launch, context: ExecutionContext) -> None:
        self.launch, self.context = launch, context
        self.runs = 0

    async def open(self, native_id: str | None) -> str:
        assert self.context.agent_call is None
        return "inert-child"

    async def run(self, text: str | Turn) -> AsyncIterator[Event]:
        self.runs += 1
        yield Event("started")
        yield Event("message", {"text": text})
        yield Event("completed", {"status": "completed"})

    async def interrupt(self) -> None:
        pass

    async def respond(self, request_id: str, answer: dict[str, Any]) -> None:
        raise AssertionError("inert child cannot request approval")

    async def close(self) -> None:
        pass


async def check_delegation(root: Path, harness: str, mode: str) -> None:
    require_offline_container()
    root.mkdir()
    workspace, child_work, child_home = (
        root / name for name in ("parent", "child", "native")
    )
    for path in (workspace, child_work, child_home):
        path.mkdir()
    nonce = uuid.uuid4().hex
    bus_config = root / "bus.toml"
    bus_config.write_text(
        f"[server]\nstate_dir={json.dumps(str(root / 'bus'))}\ntranscript_roots=[]\n"
    )
    config = WebConfig(
        state=root / "state",
        owner_key="a" * 43,
        dashboard=True,
        bus_config=bus_config,
        profiles={
            "parent": Launch(
                harness, workspace, instructions="Instruction nonce: " + nonce
            ),
            "child": Launch(
                harness, child_work, runner="container", native_home=child_home
            ),
        },
        delegation={"parent": Delegation(mode, ("child",), 1)},
    )
    model = DelegationModel(nonce)
    children: list[InertChild] = []
    runners: list[Runner] = []

    class ProbeRunner(Runner):
        def command(self) -> list[str]:
            return [
                sys.executable,
                "-c",
                "import runpy,sys; sys.path.insert(0, "
                + repr(str(Path(__file__).resolve().parents[1]))
                + "); sys.argv=['native-mcp', "
                + repr(model.url)
                + "]; runpy.run_module('tests.native_mcp', run_name='__main__')",
            ]

    def factory(launch: Launch, context: ExecutionContext) -> Adapter:
        if launch.runner == "container":
            child = InertChild(launch, context)
            children.append(child)
            return child
        runner = ProbeRunner(launch, context)
        runners.append(runner)
        return runner

    app = create_app(config, factory)
    with model:
        async with service_lifespan(app):
            manager = app.state.conversations
            cid = manager.create("parent")
            manager.submit(
                cid, "delegate", "Exercise delegation, then the ordinary bus tool."
            )
            approvals = 0
            async with asyncio.timeout(150):
                while True:
                    snapshot = manager.snapshot(cid)
                    assert not snapshot["error"], snapshot["error"]
                    for approval in snapshot["approvals"]:
                        details = json.dumps(approval["details"])
                        assert (
                            "arke_send" in details and "request_agent" not in details
                        ), details
                        approvals += 1
                        await manager.answer(
                            cid, approval["id"], {"allow": approvals == 2}
                        )
                    if model.finished and snapshot["active"] is None:
                        break
                    await asyncio.sleep(0.02)
            assert approvals == 2 and not model.errors, model.diagnostics()
            rows = manager.db.execute("SELECT * FROM child_receipts").fetchall()
            assert len(rows) == 1 and rows[0]["child_id"] == model.child
            assert model.child is not None
            if mode == "approval":
                assert not children and manager.snapshot(model.child)["paused"]
                manager.resume(model.child)
            async with asyncio.timeout(10):
                while (
                    not children
                    or not children[0].runs
                    or manager.snapshot(model.child)["active"] is not None
                ):
                    await asyncio.sleep(0.01)
            assert len(children) == 1 and children[0].runs == 1
            messages = app.state.dashboard.bus.messages
            assert not any(m.get("text") == "deny_bus" + nonce for m in messages)
            sent = [m for m in messages if m.get("text") == "allow_bus" + nonce]
            assert len(sent) == 1
            assert (
                sent[0]["from"]
                == app.state.dashboard.bus.agents["managed-" + cid]["name"]
            )
    assert all(
        r.process is not None and r.process.returncode is not None for r in runners
    )
    print(
        f"Passed {harness} native delegation ({mode}), exact retry, inspection and permission boundary.",
        flush=True,
    )


if __name__ == "__main__":
    # Ensure the mounted test package and installed app are importable in the
    # child without modifying the worker's native/MCP environment.
    asyncio.run(worker(sys.argv[1]))
