"""Process ownership and private-path regressions. No real native/model calls."""

from __future__ import annotations

import asyncio
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from arke.delegation import Delegation
from arke.diagnostics import StderrTail
from arke.execution import ExecutionContext
from arke.harnesses import Launch
from arke.harnesses.base import native_data_paths, owner_native_paths
from arke.runner import Runner, validate_isolation
from arke.sessions import Conversations
from tests.native_fixtures import CODEX_FIXTURE
from tests.test_harness_adapters import clear_billing
from tests.test_runner import executable
from tests.test_sessions import FakeAdapter, until


@pytest.mark.parametrize(
    "harness,variable", [("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR")]
)
@pytest.mark.parametrize("mount", ["workspace", "native"])
@pytest.mark.parametrize("nested", [False, True])
def test_defaults_stay_private_with_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    variable: str,
    mount: str,
    nested: bool,
) -> None:
    owner = tmp_path / "owner"
    monkeypatch.setattr(Path, "home", lambda: owner)
    monkeypatch.setenv(variable, "overridden")
    secret = owner / ("." + harness)
    selected = secret / "history" if nested else secret
    selected.mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    profile = Launch(
        harness,
        selected if mount == "workspace" else other,
        runner="container",
        native_home=selected if mount == "native" else other,
    )
    with pytest.raises(ValueError):
        validate_isolation(profile, owner_native_paths(tmp_path))
    binding = native_data_paths(Launch(harness, tmp_path))
    assert tmp_path / "overridden" in binding
    assert secret not in binding
    alias = tmp_path / "alias"
    alias.symlink_to(selected)
    with pytest.raises(ValueError):
        validate_isolation(
            Launch(harness, alias, runner="container", native_home=other),
            owner_native_paths(tmp_path),
        )


def test_idle_failure_pauses_without_running_queued_work(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = Conversations(
            tmp_path / "state.db", {"code": Launch("codex", tmp_path)}, FakeAdapter
        )
        try:
            cid = manager.create("code")
            manager.submit(cid, "one", "one")
            await until(lambda: manager._rt(cid).started)
            worker = manager._rt(cid).adapter
            assert isinstance(worker, FakeAdapter)
            worker.finish()
            await until(lambda: manager.snapshot(cid)["active"] is None)
            worker.context.fail(RuntimeError("worker went away"))
            await until(lambda: manager._rt(cid).task is None)
            assert worker.closed and manager.snapshot(cid)["paused"]
            manager.submit(cid, "two", "two")
            assert worker.sent == ["one"]
            assert manager.snapshot(cid)["queue"][0]["status"] == "queued"
            manager.resume(cid)
            await until(lambda: manager._rt(cid).started)
            replacement = manager._rt(cid).adapter
            assert isinstance(replacement, FakeAdapter) and replacement is not worker
            assert replacement.sent == ["two"]
            replacement.finish()
            await until(lambda: manager.snapshot(cid)["active"] is None)
        finally:
            await manager.close()

    asyncio.run(scenario())


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def native_with_descendant(tmp_path: Path) -> tuple[Path, Path]:
    record = tmp_path / "pids.json"
    source = CODEX_FIXTURE.replace(
        "import json, sys",
        "import json, sys, os, subprocess\nfrom pathlib import Path\n"
        + "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        + f"Path({str(record)!r}).write_text(json.dumps([os.getpid(), child.pid]))",
    )
    return executable(tmp_path, "codex", source), record


@pytest.mark.parametrize("victim", ["supervisor", "worker"])
def test_abrupt_death_stops_owned_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, victim: str
) -> None:
    clear_billing(monkeypatch)
    native, record = native_with_descendant(tmp_path)
    ready = tmp_path / "ready.json"
    script = """
import asyncio, json, sys
from pathlib import Path
from arke.harnesses import Launch
from arke.runner import Runner
async def main():
    runner = Runner(Launch('codex', Path(sys.argv[1]), executable=sys.argv[2]))
    try:
        await runner.open(None)
        Path(sys.argv[3]).write_text(json.dumps(runner.process.pid))
        await asyncio.sleep(120)
    finally:
        await runner.close()
asyncio.run(main())
"""
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(tmp_path), str(native), str(ready)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    group = None
    try:
        deadline = time.monotonic() + 15
        while not ready.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        group = json.loads(ready.read_text())
        native_pid, descendant = json.loads(record.read_text())
        os.kill(process.pid if victim == "supervisor" else group, signal.SIGKILL)
        deadline = time.monotonic() + 18
        while any(alive(pid) for pid in (group, native_pid, descendant)):
            assert time.monotonic() < deadline, "execution survived its owner"
            time.sleep(0.02)
    finally:
        for target in (group, process.pid):
            if target is not None:
                try:
                    os.killpg(target, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        process.wait(timeout=5)


def test_stderr_is_bounded_and_private(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class FailingRunner(Runner):
        def command(self) -> list[str]:
            return [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('x'*100000+'PRIVATE-SENTINEL'); sys.exit(125)",
            ]

    async def scenario() -> None:
        runner = FailingRunner(Launch("codex", tmp_path))
        try:
            with pytest.raises(Exception) as error:
                await runner.open(None)
            assert "PRIVATE-SENTINEL" not in str(error.value)
            assert len(runner.diagnostics.data) <= 8192
            assert "PRIVATE-SENTINEL" in caplog.text
        finally:
            await runner.close()

    asyncio.run(scenario())


def test_stderr_close_does_not_wait_for_inherited_pipe() -> None:
    async def scenario() -> None:
        tail = StderrTail()
        tail.start(asyncio.StreamReader())
        await asyncio.wait_for(tail.close(), 1)
        assert tail.task is not None and tail.task.done()

    asyncio.run(scenario())


def test_failed_container_removal_still_cleans_local_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        runner = Runner(Launch("codex", tmp_path))
        runner.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "pass",
            start_new_session=True,
        )
        await runner.process.wait()
        runner.container = "synthetic-container"
        runner.diagnostics.start(asyncio.StreamReader())
        callback = asyncio.create_task(asyncio.sleep(120))
        runner.callbacks.add(callback)

        async def missing(
            *args: object, **kwargs: object
        ) -> asyncio.subprocess.Process:
            raise FileNotFoundError("Docker executable disappeared")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
        with pytest.raises(RuntimeError, match="Could not run Docker cleanup"):
            await runner.close()
        assert callback.cancelled()
        assert runner.diagnostics.task is not None and runner.diagnostics.task.done()

    asyncio.run(scenario())


def test_worker_bootstrap_cannot_kill_embedding_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from arke import worker

    async def serve() -> None:
        pass

    def forbidden(*args: object) -> None:
        raise AssertionError("embedding process group was signalled")

    monkeypatch.setattr(worker, "serve", serve)
    monkeypatch.setattr(worker.os, "getpgrp", lambda: -1)
    monkeypatch.setattr(worker.os, "killpg", forbidden)
    asyncio.run(worker.owned_serve())


@pytest.mark.parametrize("owned", [False, True])
def test_worker_deadline_survives_cancellation_resistant_cleanup(
    tmp_path: Path,
    owned: bool,
) -> None:
    script = """
import asyncio
from arke import worker
from arke.harnesses import Event
class Native:
    async def open(self, native_id): return 'fake'
    async def close(self):
        while True:
            try: await asyncio.sleep(60)
            except asyncio.CancelledError: pass
worker.adapter = lambda *args, **kwargs: Native()
worker.WORKER_SHUTDOWN_GRACE = 0.1
worker.main()
"""
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=owned,
    )
    request = {
        "id": 1,
        "method": "open",
        "params": {
            "launch": {"harness": "codex", "cwd": str(tmp_path)},
            "native_id": None,
        },
    }
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write((json.dumps(request) + "\n").encode())
        process.stdin.flush()
        assert select.select([process.stdout], [], [], 5)[0], (
            "native open did not finish"
        )
        assert json.loads(process.stdout.readline())["result"] == "fake"
        process.stdin.close()
        process.stdin = None
        process.communicate(timeout=5)
        assert process.returncode == (-signal.SIGKILL if owned else 1)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_child_acceptance_uses_default_private_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = tmp_path / "owner"
    monkeypatch.setattr(Path, "home", lambda: owner)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "custom-native"))
    private = owner / ".codex"
    private.mkdir(parents=True)
    home = tmp_path / "child-home"
    home.mkdir()

    async def scenario() -> None:
        manager = Conversations(
            tmp_path / "state.db",
            {
                "parent": Launch("codex", tmp_path),
                "child": Launch("codex", private, runner="container", native_home=home),
            },
            FakeAdapter,
            delegation={"parent": Delegation("approval", ("child",))},
        )
        try:
            cid = manager.create("parent")
            manager.submit(cid, "one", "delegate")
            await until(lambda: manager._rt(cid).started)
            with pytest.raises(ValueError, match="overlaps"):
                manager.request_agent(
                    cid,
                    manager._rt(cid).execution_id or "",
                    profile="child",
                    task="work",
                    request_id="child",
                )
            assert (
                manager.db.execute("SELECT count(*) FROM child_receipts").fetchone()[0]
                == 0
            )
            assert len(manager.list_conversations()) == 1
            with pytest.raises(ValueError, match="overlaps"):
                manager._child_launch(manager.profiles["child"], ExecutionContext())
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_native_startup_diagnostics_never_enter_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clear_billing(monkeypatch)
    native = executable(
        tmp_path,
        "codex",
        "import sys\nsys.stderr.write('PRIVATE-NATIVE-SENTINEL')\nsys.exit(2)",
    )

    async def scenario() -> None:
        manager = Conversations(
            tmp_path / "state.db",
            {"code": Launch("codex", tmp_path, executable=str(native))},
        )
        try:
            cid = manager.create("code")
            manager.submit(cid, "one", "hello")
            await until(
                lambda: (
                    manager.snapshot(cid)["paused"] and manager._rt(cid).task is None
                )
            )
            assert "PRIVATE-NATIVE-SENTINEL" in caplog.text
            assert "PRIVATE-NATIVE-SENTINEL" not in json.dumps(manager.snapshot(cid))
            assert "PRIVATE-NATIVE-SENTINEL" not in json.dumps(
                manager.history_page(cid)
            )
            assert "Codex initialization failed" in manager.snapshot(cid)["error"]
            assert manager.snapshot(cid)["queue"][0]["status"] == "queued"
        finally:
            await manager.close()

    asyncio.run(scenario())
