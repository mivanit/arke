"""Credential-free deployment acceptance. Requires an installed browser.

Default mode requires Docker. --local-fixtures exercises web/worker integration
with scripted native processes, without asserting container isolation.

Run `make test-deployment`. Only synthetic state is mounted into workers; native
CLI probes and managed workers all run with Docker networking disabled. The
supervisor and browser communicate over loopback. No vendor credentials are used.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path

import httpx
import uvicorn

from arke.delegation import Delegation
from arke.execution import ExecutionContext
from arke.harnesses import Launch
from arke.runner import Runner
from arke.webapp import create_app, server_config
from arke.webconfig import WebConfig
from tests.container_acceptance import check as boundary_check
from tests.native_fixtures import CLAUDE_FIXTURE, CODEX_FIXTURE

ROOT = Path(__file__).resolve().parents[1]


class OfflineRunner(Runner):
    """Add network isolation to the unmodified production worker command."""

    def command(self) -> list[str]:
        if self.launch.runner != "container":
            raise ValueError("deployment tests must execute workers in containers")
        command = super().command()
        command.insert(2, "--network=none")
        return command


def fixtures(
    workspace: Path, harness: str, *, local: bool = False, child: bool = False
) -> None:
    source = CODEX_FIXTURE if harness == "codex" else CLAUDE_FIXTURE
    # Record protocol traffic to verify native resume rather than a fresh session.
    source = source.replace(
        "import json, sys",
        "import json, sys\n"
        + r"""
import socket, tomllib, uuid
from pathlib import Path
def record(value):
    with Path("protocol.jsonl").open("a") as out:
        out.write(json.dumps(value) + "\n")
record({"argv": sys.argv})
def tool_socket(server, variable):
    address = None
    for index, arg in enumerate(sys.argv):
        if arg.startswith("mcp_servers." + server + ".env="):
            address = tomllib.loads("env=" + arg.split("=", 1)[1])["env"].get(variable)
        if arg == "--mcp-config":
            address = json.loads(sys.argv[index + 1])["mcpServers"].get(server, {}).get("env", {}).get(variable)
    return address
def host_call(address, namespace, operation, data):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect("\0" + address[1:])
        connection.sendall((json.dumps({"namespace": namespace, "tool": operation, "data": data}) + "\n").encode())
        return json.loads(connection.makefile("rb").readline())
def bus():
    address = tool_socket("arke", "ARKE_MANAGED_SOCKET")
    if address:
        result = host_call(address, "bus", "send", {
            "to": ["human"], "text": "container bus fixture", "request_id": uuid.uuid4().hex
        })
        assert "result" in result, result
        record({"bus": "passed"})
def delegate():
    address = tool_socket("arke_agents", "ARKE_AGENT_SOCKET")
    data = {"profile": "child", "task": "Complete the delegated fixture task", "name": "Delegated fixture child", "request_id": "fixture-child"}
    if CHILD:
        assert address is None, "child inherited service tools"
        bus_address = tool_socket("arke", "ARKE_MANAGED_SOCKET")
        if bus_address:
            assert "error" in host_call(bus_address, "agent", "request", data)
        record({"child_delegation_denied": True})
        return
    assert address, "parent lacks injected delegation transport"
    first = host_call(address, "agent", "request", data)
    if "error" in first:
        # Graceful stop closes delegation before the approved turn finishes.
        assert first["error"] == "this agent execution cannot delegate", first
        record({"delegation_stopped": True})
        return
    retry = host_call(address, "agent", "request", data)
    assert retry == first, (first, retry)
    status = host_call(address, "agent", "inspect", {"child_id": first["result"]["id"]})
    assert status["result"]["id"] == first["result"]["id"]
    record({"child": first["result"]["id"], "creation_retry": True})
""",
    )
    source = source.replace(
        "    message = json.loads(line)",
        "    message = json.loads(line)\n    record(message)",
    )
    source = source.replace("        turn += 1", "        turn += 1\n        bus()")
    source = source.replace(
        '        assert message["result"]["decision"] in ("accept", "decline")',
        '        assert message["result"]["decision"] in ("accept", "decline")\n        delegate()',
    ).replace(
        '        pending = None\n        emit({"type": "assistant"',
        '        pending = None\n        delegate()\n        emit({"type": "assistant"',
    )
    source = f"CHILD = {child!r}\n" + source
    executable = workspace / "native-fixture"
    python = sys.executable if local else "/app/.venv/bin/python"
    executable.write_text(f"#!{python}\n" + source)
    executable.chmod(0o700)


async def removed(runner: Runner) -> None:
    assert runner.process is not None and runner.process.returncode is not None
    assert runner.container
    process = await asyncio.create_subprocess_exec(
        "docker",
        "container",
        "inspect",
        runner.container,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(10):
        _, stderr = await process.communicate()
    assert process.returncode and b"No such" in stderr, stderr.decode()


async def image_probes(image: str, directory: Path) -> None:
    workspace, home = directory / "workspace", directory / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    tests = workspace / "fixtures/tests"
    tests.mkdir(parents=True)
    for name in (
        "__init__.py",
        "native_contract.py",
        "native_execution.py",
        "native_mcp.py",
        "scripted_model.py",
    ):
        shutil.copyfile(ROOT / "tests" / name, tests / name)
    runner = OfflineRunner(
        Launch("codex", workspace, runner="container", native_home=home, image=image)
    )
    command = runner.command()
    command[-2:] = [
        "-c",
        """
import asyncio, runpy, sys
from pathlib import Path
import arke.webapp
assert Path(arke.webapp.__file__).is_relative_to('/app'), arke.webapp.__file__
sys.path.insert(0, '/workspace/fixtures')
from tests.native_contract import probe
asyncio.run(probe(thread=True))
runpy.run_module('tests.native_execution', run_name='__main__')
""",
    ]
    try:
        process = await asyncio.create_subprocess_exec(*command)
        runner.process = process
        async with asyncio.timeout(600):
            code = await process.wait()
        assert code == 0, "installed native contract/execution probe failed"
    finally:
        if runner.container:
            cleanup = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                runner.container,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            async with asyncio.timeout(15):
                await cleanup.wait()
        if runner.process and runner.process.returncode is None:
            runner.process.kill()
            await runner.process.wait()
    await removed(runner)


@contextlib.asynccontextmanager
async def serving(
    config: WebConfig, runners: list[Runner], *, local: bool = False
) -> AsyncGenerator[str]:
    def factory(launch: Launch, context: ExecutionContext) -> Runner:
        # Only our scripted executable runs in this mode. The production
        # container path remains the default and keeps its removal assertions.
        runner = (
            Runner(
                replace(
                    launch,
                    runner="local",
                    native_home=None,
                    executable=str(launch.cwd / "native-fixture"),
                ),
                context,
            )
            if local
            else OfflineRunner(launch, context)
        )
        runners.append(runner)
        return runner

    app = create_app(config, factory)
    policy = server_config(config, app)
    policy.log_level = "warning"
    policy.access_log = False
    policy.configure_logging()
    server = uvicorn.Server(policy)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("web service exited before startup")
                    await asyncio.sleep(0.05)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 60)
    assert app.state.conversations.closed
    for runner in runners:
        if local:
            assert runner.container is None
            assert runner.process is not None and runner.process.returncode is not None
        else:
            await removed(runner)


async def browser(url: str, mode: str, phase: str, cid: str = "") -> str:
    process = await asyncio.create_subprocess_exec(
        "node",
        str(ROOT / "tests/deployment_browser.cjs"),
        url,
        mode,
        phase,
        cid,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(180):
            stdout, _ = await process.communicate()
        assert process.returncode == 0, f"browser scenario failed: {mode}/{phase}"
        return json.loads(stdout)["cid"]
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def managed(
    image: str, root: Path, harness: str, dashboard: bool, *, local: bool = False
) -> None:
    mode = "dashboard" if dashboard else "standalone"
    root.mkdir(parents=True)
    profiles = {}
    for name in ("shared", "private", "child"):
        workspace, home = root / name / "workspace", root / name / "home"
        workspace.mkdir(parents=True)
        home.mkdir()
        fixtures(workspace, harness, local=local, child=name == "child")
        profiles[name] = Launch(
            harness,
            workspace,
            runner="container",
            native_home=home,
            image=image,
            executable="/workspace/native-fixture",
        )
    bus = root / "bus.toml"
    bus.write_text(
        f"[server]\nstate_dir={json.dumps(str(root / 'bus'))}\ntranscript_roots=[]\n"
    )
    config = WebConfig(
        state=root / "state",
        profiles=profiles,
        owner_key="a" * 43,
        chat_key="b" * 43,
        shared_profile="shared",
        dashboard=dashboard,
        bus_config=bus,
        delegation={name: Delegation("approval", ("child",), 1) for name in profiles},
    )
    runners: list[Runner] = []
    async with serving(config, runners, local=local) as url:
        cid = await browser(url, mode, "initial")
        assert not (profiles["child"].cwd / "protocol.jsonl").exists(), (
            "approval-mode child started before owner resume"
        )
    assert runners, "browser did not start a worker"
    workspace = profiles["private" if dashboard else "shared"].cwd
    before = (workspace / "protocol.jsonl").read_text()
    resumed: list[Runner] = []
    async with serving(config, resumed, local=local) as url:
        # Startup and a browser reading state must not launch/replay native work.
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            result = await client.get(
                f"/api/conversations/{cid}",
                headers={"Authorization": "Bearer " + config.owner_key},
            )
            assert result.status_code == 200 and result.json()["paused"]
        assert not resumed
        assert (workspace / "protocol.jsonl").read_text() == before
        assert await browser(url, mode, "recovery", cid) == cid
        assert not (profiles["child"].cwd / "protocol.jsonl").exists()
        assert await browser(url, mode, "delegation", cid) == cid
        if dashboard:
            async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                inbox = await client.get(
                    "/log?agent=human",
                    headers={
                        "Authorization": "Bearer " + config.owner_key,
                        "X-Agent-As": "human",
                    },
                )
                assert inbox.status_code == 200, inbox.text
                assert "container bus fixture" in inbox.text, inbox.text
    records = [
        json.loads(line)
        for line in (workspace / "protocol.jsonl").read_text().splitlines()
    ]
    if harness == "codex":
        turns = [r["params"] for r in records if r.get("method") == "turn/start"]
        assert turns
        assert all(
            (
                "sandboxPolicy" not in turn
                if local
                else turn["sandboxPolicy"]
                == {"type": "externalSandbox", "networkAccess": "enabled"}
            )
            and turn["approvalPolicy"] == "untrusted"
            and turn["approvalsReviewer"] == "user"
            for turn in turns
        )
        assert any(
            r.get("method") == "thread/resume"
            and r["params"]["threadId"] == "thread-fixture"
            for r in records
        )
    else:
        assert any("--resume=claude-fixture" in r.get("argv", []) for r in records)
    assert any(r.get("bus") == "passed" for r in records) == dashboard
    children = {r["child"] for r in records if r.get("creation_retry")}
    assert len(children) == 1, "creation retry or restart duplicated the child"
    child_records = [
        json.loads(line)
        for line in (profiles["child"].cwd / "protocol.jsonl").read_text().splitlines()
    ]
    assert any(r.get("child_delegation_denied") for r in child_records)
    print(
        f"Passed {harness} {mode} ({'scripted local workers' if local else 'container workers'}): browser chat, approvals, redirect, restart, stop/resume, archive/restore, scoped bus calls, child creation/retry/resume, worker cleanup.",
        flush=True,
    )


async def crash_container(image: str, root: Path) -> None:
    """Kill the owning supervisor, not the worker; require actual container exit."""
    root.mkdir()
    workspace, home = root / "workspace", root / "home"
    workspace.mkdir()
    home.mkdir()
    fixtures(workspace, "codex")
    ready = root / "container.txt"
    script = """
import asyncio, sys
from pathlib import Path
from arke.harnesses import Launch
from tests.deployment_ci import OfflineRunner
async def main():
    runner = OfflineRunner(Launch('codex', Path(sys.argv[1]), runner='container', native_home=Path(sys.argv[2]), image=sys.argv[3], executable='/workspace/native-fixture'))
    try:
        await runner.open(None)
        Path(sys.argv[4]).write_text(runner.container)
        await asyncio.sleep(120)
    finally:
        await runner.close()
asyncio.run(main())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(workspace),
        str(home),
        image,
        str(ready),
        start_new_session=True,
    )
    name = None
    try:
        async with asyncio.timeout(100):
            while not ready.exists():
                assert process.returncode is None, "crash probe failed at startup"
                await asyncio.sleep(0.05)
        name = ready.read_text()
        process.kill()
        await process.wait()
        async with asyncio.timeout(30):
            while True:
                probe = await asyncio.create_subprocess_exec(
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    "name=^/" + name + "$",
                    stdout=asyncio.subprocess.PIPE,
                )
                output, _ = await probe.communicate()
                assert probe.returncode == 0
                if not output.strip():
                    break
                await asyncio.sleep(0.1)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        if name is not None:
            cleanup = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(cleanup.wait(), 15)
    print("Passed container cleanup after abrupt supervisor death.", flush=True)


async def check(image: str, root: Path, *, local: bool = False) -> None:
    # Do not inherit vendor overrides, owner homes, proxy credentials or bus IDs.
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in (
            "PATH",
            "ARKE_CHROME",
            "ARKE_PLAYWRIGHT_MODULE",
            "PLAYWRIGHT_BROWSERS_PATH",
        )
    }
    home, tmp = root / "supervisor-home", root / "tmp"
    home.mkdir()
    tmp.mkdir()
    os.environ.clear()
    os.environ.update(
        env | {"HOME": str(home), "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"}
    )
    if not local:
        boundary_check(image, root)
        await image_probes(image, root / "image")
        await crash_container(image, root / "crash")
    for harness in ("claude", "codex"):
        for dashboard in (False, True):
            await managed(
                image, root / f"{harness}-{dashboard}", harness, dashboard, local=local
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="arke-agent:local")
    parser.add_argument(
        "--local-fixtures",
        action="store_true",
        help="Run only scripted web/worker acceptance locally; no Docker or installed native CLIs",
    )
    args = parser.parse_args()
    root = ROOT / (
        ".temp/web-acceptance" if args.local_fixtures else ".temp/deployment"
    )
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        asyncio.run(check(args.image, Path(temp), local=args.local_fixtures))


if __name__ == "__main__":
    main()
