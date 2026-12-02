"""Delegation through a live app lifetime, fake workers, and public HTTP controls."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arke.delegation import Delegation
from arke.execution import ExecutionContext
from arke.harnesses import Launch
from arke.webapp import create_app
from arke.webconfig import WebConfig
from tests.test_conversation_web import CHAT, OWNER
from tests.test_sessions import FakeAdapter, until


def configuration(tmp_path: Path, mode: str, dashboard: bool = False) -> WebConfig:
    profiles = {}
    for name in ("parent", "child"):
        workspace, native = tmp_path / name / "workspace", tmp_path / name / "native"
        workspace.mkdir(parents=True)
        native.mkdir()
        profiles[name] = Launch(
            "codex", workspace, runner="container", native_home=native
        )
    bus = tmp_path / "bus.toml"
    bus.write_text(
        "[server]\nstate_dir = "
        + json.dumps(str(tmp_path / "bus"))
        + "\ntranscript_roots = []\n"
    )
    return WebConfig(
        state=tmp_path / "state",
        profiles=profiles,
        owner_key="a" * 43,
        chat_key="b" * 43,
        shared_profile="parent",
        allowed_hosts=("testserver",),
        dashboard=dashboard,
        bus_config=bus,
        delegation={"parent": Delegation(mode=mode, profiles=("child",))},
    )


def application(config: WebConfig) -> tuple[FastAPI, dict[Path, list[FakeAdapter]]]:
    workers: dict[Path, list[FakeAdapter]] = {}

    def factory(launch: Launch, context: ExecutionContext) -> FakeAdapter:
        worker = FakeAdapter(launch, context)
        workers.setdefault(launch.cwd, []).append(worker)
        return worker

    return create_app(config, factory), workers


async def request_child(
    app: FastAPI, workers: dict[Path, list[FakeAdapter]], parent: str
) -> dict[str, Any]:
    manager = app.state.conversations
    workspace = manager.profiles["parent"].cwd
    await until(lambda: workspace in workers and manager._rt(parent).started)
    call = workers[workspace][-1].context.agent_call
    assert call is not None
    return await call(
        "request",
        {
            "profile": "child",
            "task": "Investigate the assigned topic",
            "name": "Research child",
            "request_id": "create-research",
        },
    )


async def finish(
    app: FastAPI,
    workers: dict[Path, list[FakeAdapter]],
    cid: str,
    profile: str,
) -> None:
    workspace = app.state.conversations.profiles[profile].cwd
    await until(lambda: workspace in workers and bool(workers[workspace][-1].sent))
    workers[workspace][-1].finish()
    await until(lambda: app.state.conversations.snapshot(cid)["active"] is None)


def start_parent(client: TestClient) -> str:
    parent = client.get("/api/conversations", headers=CHAT).json()["shared"]
    response = client.post(
        f"/api/conversations/{parent}/messages",
        headers=CHAT,
        json={"request_id": "delegate", "text": "Delegate the research task"},
    )
    assert response.status_code == 200
    return parent


def resume(client: TestClient, cid: str) -> None:
    snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
    response = client.post(
        f"/api/conversations/{cid}/resume",
        headers=OWNER,
        json={"expected_control": snapshot["control_token"]},
    )
    assert response.status_code in (200, 202)


@pytest.mark.parametrize("dashboard", [False, True])
@pytest.mark.parametrize("mode", ["approval", "automatic"])
def test_child_visibility_and_owner_controls(
    tmp_path: Path, dashboard: bool, mode: str
) -> None:
    config = configuration(tmp_path, mode, dashboard)
    app, workers = application(config)
    with TestClient(app) as client:
        parent = start_parent(client)
        assert client.portal is not None
        child = client.portal.call(request_child, app, workers, parent)
        cid = child["id"]
        assert child["parent_id"] == parent
        if dashboard:
            assert (
                child["bus_name"]
                == app.state.dashboard.bus.agents["managed-" + cid]["name"]
            )
        # A repeated tool request returns the accepted child rather than spawning twice.
        assert client.portal.call(request_child, app, workers, parent)["id"] == cid
        listing = client.get("/api/conversations", headers=OWNER).json()
        assert {row["id"] for row in listing["conversations"]} == {parent, cid}
        assert (
            next(row for row in listing["conversations"] if row["id"] == cid)[
                "parent_id"
            ]
            == parent
        )
        shared = client.get("/api/conversations", headers=CHAT).json()
        assert [row["id"] for row in shared["conversations"]] == [parent]
        assert client.get(f"/api/conversations/{cid}", headers=CHAT).status_code == 403
        assert (
            client.get(f"/api/conversations/{cid}/history", headers=CHAT).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/conversations/{cid}/resume", headers=CHAT, json={}
            ).status_code
            == 401
        )
        if mode == "approval":
            assert child["paused"]
            assert config.profiles["child"].cwd not in workers
            snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
            assert [row["text"] for row in snapshot["queue"]] == [
                "Investigate the assigned topic"
            ]
            resume(client, cid)
        client.portal.call(finish, app, workers, cid, "child")
        client.portal.call(finish, app, workers, parent, "parent")
        assert workers[config.profiles["child"].cwd][-1].sent == [
            "Investigate the assigned topic"
        ]
        if dashboard:
            client.portal.call(app.state.dashboard.sync_agents)
            roster = client.get("/agents", headers=OWNER)
            assert roster.status_code == 200
            assert cid in roster.text


def test_approval_child_stays_paused_after_mode_change_and_restart(
    tmp_path: Path,
) -> None:
    config = configuration(tmp_path, "approval")
    app, workers = application(config)
    with TestClient(app) as client:
        parent = start_parent(client)
        assert client.portal is not None
        cid = client.portal.call(request_child, app, workers, parent)["id"]
        client.portal.call(finish, app, workers, parent, "parent")
        assert config.profiles["child"].cwd not in workers
    automatic = replace(
        config, delegation={"parent": Delegation(mode="automatic", profiles=("child",))}
    )
    restarted, fresh = application(automatic)
    with TestClient(restarted) as client:
        snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
        assert snapshot["paused"] and snapshot["parent_id"] == parent
        assert snapshot["queue"][0]["text"] == "Investigate the assigned topic"
        assert not fresh
        resume(client, cid)
        assert client.portal is not None
        client.portal.call(finish, restarted, fresh, cid, "child")
        assert config.profiles["parent"].cwd not in fresh


def test_paused_child_receives_terminal_mail_and_replies_after_owner_resume(
    tmp_path: Path,
) -> None:
    config = configuration(tmp_path, "approval", dashboard=True)
    app, workers = application(config)
    with TestClient(app) as client:
        parent = start_parent(client)
        assert client.portal is not None
        cid = client.portal.call(request_child, app, workers, parent)["id"]
        dashboard = app.state.dashboard
        client.portal.call(dashboard.sync_agents)
        child_name = dashboard.bus.agents["managed-" + cid]["name"]
        terminal = client.post(
            "/hook",
            headers=OWNER,
            json={
                "event": "SessionStart",
                "session_id": "terminal-fixture",
                "names": ["terminal-fixture"],
                "kind": "codex",
                "host": "fixture-host",
            },
        )
        assert terminal.status_code == 200
        sent = client.post(
            "/send",
            headers=OWNER | {"X-Agent-Session": "terminal-fixture"},
            json={
                "to": [child_name],
                "text": "Please check this detail",
                "request_id": "terminal-mail",
            },
        )
        assert sent.status_code == 200
        client.portal.call(dashboard.sync_agents)
        assert config.profiles["child"].cwd not in workers
        snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
        assert snapshot["paused"] and len(snapshot["queue"]) == 1
        resume(client, cid)

        async def exchange() -> None:
            await until(lambda: app.state.conversations._rt(cid).started)
            call = workers[config.profiles["child"].cwd][-1].context.bus_call
            assert call is not None
            inbox = await call("inbox", {})
            assert "Please check this detail" in json.dumps(inbox)
            await call("ack", {"ids": inbox["delivery"]["ids"]})
            await call(
                "send",
                {
                    "to": ["terminal-fixture"],
                    "text": "Checked",
                    "request_id": "child-reply",
                },
            )

        client.portal.call(exchange)
        inbox = client.get(
            "/inbox", headers=OWNER | {"X-Agent-Session": "terminal-fixture"}
        )
        assert inbox.status_code == 200 and "Checked" in inbox.text
        client.portal.call(finish, app, workers, cid, "child")
        client.portal.call(finish, app, workers, parent, "parent")
        client.portal.call(dashboard.sync_agents)
        assert workers[config.profiles["parent"].cwd][-1].sent == [
            "Delegate the research task"
        ]


def test_child_creation_survives_failed_bus_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configuration(tmp_path, "approval", dashboard=True)
    app, workers = application(config)
    with TestClient(app) as client:
        parent = start_parent(client)
        dashboard = app.state.dashboard
        publish = dashboard.project

        async def fail_child(cid: str) -> list[int]:
            if cid != parent:
                raise RuntimeError("fixture publication failure")
            return await publish(cid)

        assert client.portal is not None
        with monkeypatch.context() as patch:
            patch.setattr(dashboard, "project", fail_child)
            child = client.portal.call(request_child, app, workers, parent)
            cid = child["id"]
            assert child["synchronizing"] is True
            snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
            assert snapshot["synchronizing"] and snapshot["paused"]
            assert snapshot["queue"][0]["text"] == "Investigate the assigned topic"
            assert client.portal.call(request_child, app, workers, parent)["id"] == cid
            listing = client.get("/api/conversations", headers=OWNER).json()
            assert len(listing["conversations"]) == 2
        client.portal.call(dashboard.sync_agents)
        snapshot = client.get(f"/api/conversations/{cid}", headers=OWNER).json()
        assert snapshot["synchronizing"] is False
        assert cid in client.get("/agents", headers=OWNER).text
        retried = client.portal.call(request_child, app, workers, parent)
        assert retried["id"] == cid and retried["synchronizing"] is False
        assert retried["bus_name"] == dashboard.bus.agents["managed-" + cid]["name"]
        assert config.profiles["child"].cwd not in workers
        client.portal.call(finish, app, workers, parent, "parent")
