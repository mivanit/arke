"""Managed child creation and recovery, without native accounts or processes."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from arke.delegation import Delegation
from arke.harnesses import Launch
from arke.sessions import Conflict, Conversations
from arke.webconfig import load
from tests.test_sessions import FakeAdapter, until


def manager_at(path: Path, mode: str = "approval", limit: int = 4) -> Conversations:
    for name in ("parent", "child", "native"):
        (path / name).mkdir(parents=True, exist_ok=True)
    return Conversations(
        path / "state/conversations.db",
        {
            "main": Launch("codex", path / "parent"),
            "child": Launch(
                "codex", path / "child", runner="container", native_home=path / "native"
            ),
        },
        FakeAdapter,
        delegation={"main": Delegation(mode, ("child",), limit)},
    )


async def start(manager: Conversations, cid: str | None = None) -> str:
    cid = cid or manager.create("main")
    manager.submit(cid, "parent-task", "delegate some work")
    if manager.snapshot(cid)["paused"]:
        manager.resume(cid)
    await until(lambda: manager._rt(cid).started)
    return cid


async def call(
    manager: Conversations, cid: str, request_id: str = "one", **overrides: Any
) -> dict[str, Any]:
    adapter = manager._rt(cid).adapter
    assert isinstance(adapter, FakeAdapter)
    launch = adapter.context
    assert launch.agent_call is not None
    return await launch.agent_call(
        "request",
        {"profile": "child", "task": "research", "request_id": request_id} | overrides,
    )


@pytest.mark.parametrize("mode", ["disabled", "approval", "automatic"])
def test_modes_and_scoped_result(tmp_path: Path, mode: str) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path, mode)
        try:
            parent = await start(manager)
            if mode == "disabled":
                adapter = manager._rt(parent).adapter
                assert isinstance(adapter, FakeAdapter)
                assert adapter.context.agent_call is None
                with pytest.raises(ValueError, match="does not allow"):
                    manager.request_agent(
                        parent,
                        manager._rt(parent).execution_id or "",
                        profile="child",
                        task="research",
                        request_id="one",
                    )
                return
            result = await call(manager, parent)
            child = result["id"]
            manager.delegation["child"] = Delegation("automatic", ("child",))
            assert result["parent_id"] == parent
            assert result["paused"] == (mode == "approval")
            assert manager.snapshot(child)["queue"][0]["text"] == "research"
            if mode == "approval":
                await asyncio.sleep(0)
                assert manager._rt(child).adapter is None
                manager.resume(child)
            await until(lambda: manager._rt(child).started)
            child_adapter = manager._rt(child).adapter
            assert isinstance(child_adapter, FakeAdapter)
            assert child_adapter.context.agent_call is None
            with pytest.raises(Conflict, match="cannot delegate"):
                manager.request_agent(
                    child,
                    manager._rt(child).execution_id or "",
                    profile="child",
                    task="grandchild",
                    request_id="recursive",
                )
            child_adapter.finish()
            await until(lambda: manager._rt(child).active is None)
            inspected = await manager.agent_call(
                parent,
                manager._rt(parent).execution_id or "",
                "inspect",
                {"child_id": child},
            )
            assert inspected["result"] == {
                "status": "completed",
                "text": "done",
                "truncated": False,
            }
            other = manager.create("main")
            with pytest.raises(ValueError, match="only this agent"):
                await manager.agent_call(
                    parent,
                    manager._rt(parent).execution_id or "",
                    "inspect",
                    {"child_id": other},
                )
            assert manager._rt(parent).active == "parent-task"
            assert (
                len(manager.history(parent)) == 1
            )  # no completion-triggered parent input
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_retry_capacity_archive_and_config_change(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path, limit=1)
        try:
            parent = await start(manager)
            a, b = await asyncio.gather(call(manager, parent), call(manager, parent))
            assert a["id"] == b["id"]
            child = a["id"]
            with pytest.raises(Conflict, match="different content"):
                await call(manager, parent, task="different")
            with pytest.raises(Conflict, match="child limit"):
                await call(manager, parent, "two")
            manager.discard(child, "initial")
            manager.archive(child)
            assert (await call(manager, parent))["archived"] is True
            second = await call(manager, parent, "two")
            assert second["id"] != child
            manager.delegation["main"] = Delegation()
            assert (await call(manager, parent, "two"))["id"] == second["id"]
            with pytest.raises(ValueError, match="does not allow"):
                await call(manager, parent, "three")
            manager.resume(second["id"])
            await until(lambda: manager._rt(second["id"]).started)
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_creation_rollback_and_schedule_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path, "automatic")
        try:
            parent = await start(manager)
            manager.db.execute(
                "CREATE TEMP TRIGGER reject_receipt BEFORE INSERT ON child_receipts BEGIN SELECT RAISE(ABORT, 'receipt failed'); END"
            )
            with pytest.raises(sqlite3.IntegrityError, match="receipt failed"):
                await call(manager, parent)
            assert len(manager.list_conversations()) == 1
            assert (
                manager.db.execute("SELECT count(*) FROM requests").fetchone()[0] == 1
            )
            manager.db.execute("DROP TRIGGER reject_receipt")

            def fail_schedule(cid: str) -> None:
                raise RuntimeError("scheduler unavailable")

            monkeypatch.setattr(manager, "_ensure_worker", fail_schedule)
            result = await call(manager, parent)
            assert result["paused"] is True
            assert "scheduler unavailable" in manager.snapshot(result["id"])["error"]
            assert (await call(manager, parent))["id"] == result["id"]
            assert len(manager.list_conversations()) == 2
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_cancelled_creation_reply_retains_child_and_receipt(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path)
        entered = asyncio.Event()

        async def project(child: str) -> dict[str, Any]:
            entered.set()
            await asyncio.Event().wait()
            return {}

        try:
            parent = await start(manager)
            manager.child_created = project
            pending = asyncio.create_task(call(manager, parent))
            await asyncio.wait_for(entered.wait(), 3)
            children = [
                row
                for row in manager.list_conversations()
                if row["parent_id"] == parent
            ]
            assert len(children) == 1
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            manager.child_created = None
            retried = await call(manager, parent)
            assert retried["id"] == children[0]["id"]
            assert retried["paused"] is True
            assert len(manager.snapshot(retried["id"])["queue"]) == 1
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_restart_keeps_children_paused_and_receipt(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path)
        parent = await start(manager)
        child = (await call(manager, parent))["id"]
        await manager.close()
        manager = manager_at(tmp_path, "automatic")
        try:
            assert manager.snapshot(child)["paused"]
            assert manager._rt(child).adapter is None
            # Finish the interrupted parent request's uncertainty before an
            # explicit new turn. Recovery never replays accepted native work.
            for request in manager.snapshot(parent)["queue"]:
                if request["status"] == "uncertain":
                    manager.resolve(parent, request["id"])
                else:
                    manager.discard(parent, request["id"])
            manager.submit(parent, "next", "inspect previous delegation")
            manager.resume(parent)
            await until(lambda: manager._rt(parent).started)
            assert (await call(manager, parent))["id"] == child
            assert manager.snapshot(child)["paused"]
            assert manager._rt(child).adapter is None
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_stop_retires_creation_before_native_cleanup(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path)
        parent = await start(manager)
        adapter = manager._rt(parent).adapter
        assert (
            isinstance(adapter, FakeAdapter) and adapter.context.agent_call is not None
        )
        stale = adapter.context.agent_call
        try:
            manager.stop(parent, mode="after_turn")
            with pytest.raises(Conflict, match="cannot delegate"):
                await stale(
                    "request",
                    {"profile": "child", "task": "late", "request_id": "late"},
                )
            adapter.finish()
            await until(lambda: manager._rt(parent).task is None)
            manager.submit(parent, "next", "new worker")
            manager.resume(parent)
            await until(lambda: manager._rt(parent).started)
            with pytest.raises(Conflict, match="cannot delegate"):
                await stale(
                    "request",
                    {"profile": "child", "task": "late", "request_id": "late"},
                )
            assert (await call(manager, parent))["id"]
        finally:
            await manager.close()
        with pytest.raises(Conflict, match="stopping"):
            await stale("inspect", {"child_id": "anything"})

    asyncio.run(scenario())


def test_redirect_rejects_creation_from_interrupted_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path)
        try:
            parent = await start(manager)
            adapter = manager._rt(parent).adapter
            assert (
                isinstance(adapter, FakeAdapter)
                and adapter.context.agent_call is not None
            )
            callback = adapter.context.agent_call
            manager.submit(
                parent,
                "redirect",
                "change direction",
                redirect=True,
                target="parent-task",
            )
            with pytest.raises(Conflict, match="cannot delegate"):
                await callback(
                    "request",
                    {"profile": "child", "task": "old direction", "request_id": "late"},
                )
            assert len(manager.list_conversations()) == 1
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_protect_owner_native_roots_on_acceptance_and_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        manager = manager_at(tmp_path)
        try:
            parent = await start(manager)
            monkeypatch.setenv("CODEX_HOME", str(tmp_path / "native"))
            with pytest.raises(ValueError, match="overlaps private"):
                await call(manager, parent)
            monkeypatch.delenv("CODEX_HOME")
            child = (await call(manager, parent))["id"]
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "native"))
            manager.resume(child)
            await until(lambda: bool(manager.snapshot(child)["error"]))
            assert "overlaps private" in manager.snapshot(child)["error"]
            assert manager._rt(child).adapter is None
        finally:
            await manager.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "settings",
    [
        'mode="bad"',
        'mode="automatic"',
        'profiles=["missing"]',
        'profiles=["main"]',
        "max_children=true",
        "max_children=0",
        "unknown=1",
    ],
)
def test_delegation_config_rejects_invalid_policies(
    tmp_path: Path, settings: str
) -> None:
    config = tmp_path / "agent.toml"
    config.write_text(
        '[profiles.main]\nharness="codex"\ncwd="."\n[profiles.main.delegation]\n'
        + settings
    )
    with pytest.raises(ValueError):
        load(config)


def test_shared_profile_cannot_be_target(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="shared profile"):
        Conversations(
            tmp_path / "state.db",
            {"main": Launch("codex", tmp_path, runner="container")},
            delegation={"main": Delegation("automatic", ("main",))},
            shared_profile="main",
        )


def test_relative_native_home_uses_local_profile_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    async def scenario() -> None:
        manager = manager_at(tmp_path)
        try:
            native = tmp_path / "parent/native"
            native.mkdir()
            manager.profiles["child"] = replace(
                manager.profiles["child"], native_home=native
            )
            monkeypatch.setenv("CODEX_HOME", "native")
            parent = await start(manager)
            with pytest.raises(ValueError, match="overlaps private"):
                await call(manager, parent)
            assert len(manager.list_conversations()) == 1
        finally:
            await manager.close()

    asyncio.run(scenario())
