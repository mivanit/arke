"""Named users, publication boundaries and bus rooms; no credentials or model calls."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.routing import Route

from arke.access import Access, Principal, validate_rules
from arke.execution import ExecutionContext
from arke.harnesses import Event, Launch
from arke.harnesses.base import Turn
from arke.runner import Runner
from arke.sessions import Conversations
from arke.webapp import create_app
from arke.webconfig import load
from tests.test_conversation_web import config
from tests.test_sessions import FakeAdapter, until


def headers(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def test_shared_checkout_concurrency_and_shell_visibility(tmp_path: Path) -> None:
    class InspectableAdapter(Runner):
        def __init__(
            self, launch: Launch, context: ExecutionContext | None = None
        ) -> None:
            super().__init__(launch, context)
            self.fake = FakeAdapter(launch, context)

        async def open(self, native_id: str | None) -> str:
            return await self.fake.open(native_id)

        async def run(self, text: str | Turn) -> AsyncIterator[Event]:
            async for event in self.fake.run(text):
                yield event

        async def interrupt(self) -> None:
            await self.fake.interrupt()

        async def close(self) -> None:
            await self.fake.close()

        def shell_command(self) -> str | None:
            return "docker exec -it --workdir /workspace arke-worker-fixture /bin/bash"

    settings = named(tmp_path)
    store, users = accounts(settings.state)
    app = create_app(settings, InspectableAdapter)
    try:
        with TestClient(app) as client:
            ids = [
                client.post(
                    "/api/conversations",
                    headers=users["carol"],
                    json={"profile": "code", "name": name},
                ).json()["id"]
                for name in ("First", "Second")
            ]
            listing = client.get("/api/conversations", headers=users["carol"]).json()
            assert listing["profiles"][0]["runner"] == "container"
            assert len({row["cwd"] for row in listing["conversations"]}) == 1
            for cid in ids:
                assert (
                    client.post(
                        f"/api/conversations/{cid}/messages",
                        headers=users["bob"],
                        json={"text": "work", "request_id": "first"},
                    ).status_code
                    == 200
                )
            manager = app.state.conversations
            assert client.portal is not None
            client.portal.call(
                until,
                lambda: all(manager._rt(cid).started for cid in ids),
            )
            for cid in ids:
                assert (
                    client.portal.call(
                        lambda cid=cid: manager._rt(cid).context.conversation_id
                    )
                    == cid
                )
                path = f"/api/conversations/{cid}"
                operator = client.get(path, headers=users["carol"]).json()
                assert operator["shell_command"].startswith("docker exec")
                assert operator["abilities"]["shell"]
                member = client.get(path, headers=users["bob"]).json()
                assert member["runner"] == "container"
                assert "shell_command" not in member
                assert not member["abilities"]["shell"]
            store.set_groups("carol", ["member"])
            listing = client.get("/api/conversations", headers=users["carol"]).json()
            assert all("shell_command" not in row for row in listing["conversations"])
    finally:
        store.close()


def accounts(path: Path) -> tuple[Access, dict[str, dict[str, str]]]:
    store = Access(path / "access.sqlite3")
    return store, {
        name: headers(store.add_user(name, groups))
        for name, groups in {
            "alice": ["admin"],
            "bob": ["member"],
            "carol": ["operator"],
            "dave": ["member"],
        }.items()
    }


def test_permissions_and_account_transactions(tmp_path: Path) -> None:
    store, users = accounts(tmp_path)
    token = users["bob"]["Authorization"].split()[1]
    other = Access(tmp_path / "access.sqlite3")
    try:
        bob = store.authenticate(token)
        assert (
            bob and bob.allows("arke.chat.send") and not bob.allows("arke.agent.create")
        )
        assert not bob.allows("arke.unknown")
        assert (
            Principal(
                "x", "X", ("arke.*", "-arke.agent.*", "arke.agent.create")
            ).allows("arke.agent.create")
            is False
        )
        assert Principal("x", "X", ("arke.agent.*",)).allows("arke.agent.stop")
        for bad in [
            "*",
            "arke.chat.*.bad",
            "arke.typo",
            "arke.ag*",
            "--arke.chat.read",
        ]:
            with pytest.raises(ValueError):
                validate_rules([bad])
        other.set_groups("bob", ["operator"])
        assert (current := store.authenticate(token)) and current.allows(
            "arke.agent.create"
        )
        other.set_group("blocked", ["-arke.agent.stop"])
        other.set_groups("bob", ["operator", "blocked"])
        assert (current := store.authenticate(token)) and not current.allows(
            "arke.agent.stop"
        )
        with pytest.raises(ValueError):
            other.set_groups("bob", ["nonexistent"])
        assert (current := store.authenticate(token)) and not current.allows(
            "arke.agent.stop"
        )
        with pytest.raises(ValueError):
            other.add_user("rollback", ["nonexistent"])
        assert "rollback" not in [u["name"] for u in other.users()]
        other.enable("bob", False)
        assert store.authenticate(token) is None
        other.enable("bob", True)
        new = other.rotate("bob")
        assert store.authenticate(token) is None
        assert (current := store.authenticate(new)) and current.id == bob.id
        hashes = [r[0] for r in store.db.execute("SELECT digest FROM tokens")]
        assert token not in hashes and new not in hashes
        assert all(len(h) == 64 for h in hashes)
        assert all("token" not in u for u in store.users())
    finally:
        store.close()
        other.close()


def test_named_config_has_no_legacy_key(tmp_path: Path) -> None:
    settings = tmp_path / "web.toml"
    settings.write_text(
        '[web]\nnamed_users=true\nshared_profiles=["code"]\n[profiles.code]\nharness="codex"\ncwd="workspace"\n'
    )
    parsed = load(settings)
    assert (
        parsed.named_users
        and parsed.shared_profiles == ("code",)
        and not parsed.owner_key
    )
    assert not (parsed.state / "owner.key").exists()
    settings.write_text(
        settings.read_text().replace(
            "named_users=true", 'named_users=true\nowner_key_file="secret"'
        )
    )
    with pytest.raises(ValueError, match="replaces"):
        load(settings)
    assert not (tmp_path / "secret").exists()


def named(tmp_path: Path, **overrides: Any) -> Any:
    return config(
        tmp_path,
        owner_key="",
        chat_key="",
        shared_profile=None,
        named_users=True,
        shared_profiles=("code",),
        **overrides,
    )


def test_named_api_visibility_attribution_and_live_permissions(tmp_path: Path) -> None:
    settings = named(tmp_path)
    store, users = accounts(settings.state)
    app = create_app(settings, FakeAdapter)
    try:
        with TestClient(app) as client:
            assert (
                client.get("/api/conversations", headers=headers("a" * 43)).status_code
                == 401
            )
            assert (
                client.post(
                    "/api/conversations", headers=users["bob"], json={"profile": "code"}
                ).status_code
                == 403
            )
            private = client.post(
                "/api/conversations",
                headers=users["alice"],
                json={"profile": "private"},
            ).json()["id"]
            created = client.post(
                "/api/conversations",
                headers=users["carol"],
                json={"profile": "code", "name": "Shared"},
            )
            assert created.status_code == 200, created.text
            cid = created.json()["id"]
            listing = client.get("/api/conversations", headers=users["bob"]).json()
            assert [c["id"] for c in listing["conversations"]] == [cid]
            assert listing["user"]["name"] == "bob" and listing["role"] == "user"
            assert (
                client.get(
                    "/api/conversations/" + private, headers=users["bob"]
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/conversations",
                    headers=users["carol"],
                    json={"profile": "private"},
                ).status_code
                == 403
            )
            path = "/api/conversations/" + cid
            assert (
                client.post(
                    path + "/messages",
                    headers=users["bob"],
                    json={
                        "request_id": "first",
                        "text": "hello",
                        "actor": {"id": "fake"},
                    },
                ).status_code
                == 400
            )
            assert (
                client.post(
                    path + "/messages",
                    headers=users["bob"],
                    json={"request_id": "first", "text": "hello"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    path + "/messages",
                    headers=users["dave"],
                    json={"request_id": "first", "text": "hello"},
                ).status_code
                == 409
            )
            assert (
                client.post(
                    path + "/messages",
                    headers=users["bob"],
                    json={"request_id": "first", "text": "hello"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    path + "/messages",
                    headers=users["dave"],
                    json={"request_id": "second", "text": "hi"},
                ).status_code
                == 200
            )
            row = client.get(path, headers=users["bob"]).json()
            assert [r["actor"]["name"] for r in row["queue"]] == ["bob", "dave"]
            assert row["abilities"]["send"] and not row["abilities"]["interrupt"]
            assert not row["controls"]["stop"]["allowed"]
            assert (
                client.post(
                    path + "/messages",
                    headers=users["bob"],
                    json={"request_id": "redirect", "text": "stop", "interrupt": True},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    path + "/requests/second/discard", headers=users["bob"], json={}
                ).status_code
                == 403
            )
            assert (
                client.post(
                    path + "/requests/second/discard", headers=users["carol"], json={}
                ).status_code
                == 200
            )
            history = client.get(path + "/history", headers=users["bob"]).json()[
                "history"
            ]
            assert any(
                e["kind"] == "control" and e["data"]["actor"]["name"] == "carol"
                for e in history
            )
            store.set_groups("bob", ["operator"])
            assert client.get(path, headers=users["bob"]).json()["controls"][
                "stop_now"
            ]["allowed"]
            store.set_group("no_stop", ["-arke.agent.stop"])
            store.set_groups("bob", ["operator", "no_stop"])
            assert not client.get(path, headers=users["bob"]).json()["controls"][
                "stop"
            ]["allowed"]
            store.enable("bob", False)
            assert client.get(path, headers=users["bob"]).status_code == 401
            # Revoking the sender does not silently cancel accepted work.
            assert (
                client.get(path, headers=users["alice"]).json()["queue"][0]["actor"][
                    "name"
                ]
                == "bob"
            )
    finally:
        store.close()


def test_named_stream_revocation_without_native_events(tmp_path: Path) -> None:
    async def scenario() -> None:
        settings = named(tmp_path)
        store, users = accounts(settings.state)
        app = create_app(settings, FakeAdapter)
        try:
            async with app.router.lifespan_context(app):
                cid = app.state.conversations.create("code")
                endpoint = next(
                    r.endpoint
                    for r in app.routes
                    if isinstance(r, Route)
                    and r.path == "/api/conversations/{cid}/events"
                )
                request = Request(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": "/api/conversations/" + cid + "/events",
                        "headers": [
                            (b"authorization", users["bob"]["Authorization"].encode())
                        ],
                    }
                )
                response = await endpoint(cid, request)
                iterator = response.body_iterator
                first = await anext(iterator)
                assert "event: snapshot" in first
                store.set_groups("bob", [])
                async with asyncio.timeout(3):
                    frames = []
                    async for frame in iterator:
                        frames.append(frame)
                assert any("event: access_revoked" in f for f in frames)
                assert not any("event: snapshot" in f for f in frames)
        finally:
            store.close()

    asyncio.run(scenario())


def test_publication_requires_fresh_isolated_native_state(tmp_path: Path) -> None:
    settings = named(tmp_path)
    with (
        pytest.raises(ValueError, match="container"),
        TestClient(
            create_app(replace(settings, shared_profiles=("private",)), FakeAdapter)
        ),
    ):
        pass

    async def old() -> None:
        manager = Conversations(
            settings.state / "conversations.sqlite3", settings.profiles
        )
        cid = manager.create("code")
        manager._change(cid, native_id="old-private-native")
        await manager.close()

    asyncio.run(old())
    with (
        pytest.raises(ValueError, match="private native history"),
        TestClient(create_app(settings, FakeAdapter)),
    ):
        pass


@pytest.mark.parametrize("published_profile", ["code", "renamed"])
def test_named_migration_rejects_owner_only_legacy_binding(
    tmp_path: Path, published_profile: str
) -> None:
    async def scenario() -> None:
        legacy = config(tmp_path, chat_key="")
        app = create_app(legacy, FakeAdapter)
        async with app.router.lifespan_context(app):
            cid = app.state.shared
            app.state.conversations._change(cid, native_id="owner-only-history")
            assert not app.state.conversations._row(cid)["shared"]

        # The legacy marker can exist even when no chat credential was enabled.
        # Renaming its profile must not let the same native storage be published.
        migrated = replace(
            legacy,
            owner_key="",
            shared_profile=None,
            named_users=True,
            shared_profiles=(published_profile,),
            profiles={
                "private": legacy.profiles["private"],
                published_profile: legacy.profiles["code"],
            },
        )
        with pytest.raises(ValueError, match="private native history"):
            rejected = create_app(migrated, FakeAdapter)
            async with rejected.router.lifespan_context(rejected):
                pass

        # Correcting configuration after rejection preserves the private history.
        workspace, native = tmp_path / "fresh-workspace", tmp_path / "fresh-native"
        workspace.mkdir()
        native.mkdir()
        corrected = replace(
            migrated,
            shared_profiles=("fresh",),
            profiles=legacy.profiles
            | {
                "fresh": replace(
                    legacy.profiles["code"], cwd=workspace, native_home=native
                )
            },
        )
        accepted = create_app(corrected, FakeAdapter)
        async with accepted.router.lifespan_context(accepted):
            manager = accepted.state.conversations
            old = manager._row(cid)
            assert not old["shared"] and old["native_id"] == "owner-only-history"
            assert manager._row(manager.create("fresh"))["shared"]

    asyncio.run(scenario())


def test_named_turn_authorship_is_not_tool_authority(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake = FakeAdapter(Launch("codex", tmp_path))
        manager = Conversations(
            tmp_path / "conversation.db", {"code": fake.launch}, lambda *_: fake
        )
        try:
            cid = manager.create("code")
            manager.submit(cid, "one", "hello", actor={"id": "alice", "name": "Alice"})
            manager.submit(cid, "two", "world", actor={"id": "bob", "name": "Bob"})
            await until(lambda: len(fake.sent) == 1)
            assert isinstance(fake.sent[0], str)
            assert "Alice" in fake.sent[0] and fake.sent[0].endswith("hello")
            fake.finish()
            await until(lambda: len(fake.sent) == 2)
            assert isinstance(fake.sent[1], str)
            assert "Bob" in fake.sent[1] and fake.sent[1].endswith("world")
            # Human authority is not attached to a native execution context.
            assert not hasattr(fake.context, "principal")
            history = manager.history_page(cid)["history"]
            assert [
                h["data"]["actor"]["id"] for h in history if h["kind"] == "user"
            ] == ["alice", "bob"]
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_human_rooms_restart_and_never_default_join(bus: Any) -> None:
    from server import Bus, HttpError

    bus.declare_project("/humans", auto_join=False)
    assert "/humans" in [p["path"] for p in bus.project_tree()]
    assert not bus.auto_join("/humans") and not bus.auto_join("/humans/child")
    assert bus.auto_join("/other")
    for name in ("alice", "bob"):
        result = bus.send(
            "human",
            {"to": ["/humans"], "text": "hello", "request_id": "same"},
            actor={"id": name, "name": name},
        )
        assert result["reach"] == []
    assert len(bus.messages) == 2
    result = bus.send(
        "human",
        {"to": ["/humans"], "text": "hello", "request_id": "same"},
        actor={"id": "alice", "name": "alice"},
    )
    assert result["replayed"] and len(bus.messages) == 2
    with pytest.raises(HttpError):
        bus.send("human", {"to": ["/typo"], "text": "no"})
    bus.hook(
        {
            "session_id": "robot",
            "event": "SessionStart",
            "names": ["robot"],
            "kind": "claude",
            "host": "remote",
            "repo": "humans",
        }
    )
    assert bus.agents["robot"]["projects"] == {}
    # Repeat an existing agent's hook with its one-time marker cleared to cover both default enrollment paths.
    with bus.change():
        bus.agents["robot"].pop("default_project", None)
        bus.save()
    bus.hook({"session_id": "robot", "event": "UserPromptSubmit", "repo": "humans"})
    assert bus.agents["robot"]["projects"] == {}
    bus.send("robot", {"to": ["human"], "text": "old destination"}, sid="robot")
    room = bus.log_view({"project": "/humans", "scope": "room"})
    assert len(room) == 2 and {m["author"]["name"] for m in room} == {"alice", "bob"}
    another = Bus(bus.state_file, bus._config)
    try:
        assert another.declared_projects["/humans"] == {"auto_join": False}
        assert len(another.log_view({"project": "/humans", "scope": "room"})) == 2
    finally:
        another.store.close()


def test_dashboard_human_routes_and_locked_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arke import server

    monkeypatch.setattr(server, "STATE_DIR", tmp_path / "bus")
    monkeypatch.setattr(server, "LOG_FILE", tmp_path / "bus/log.jsonl")
    monkeypatch.setattr(server, "SETTINGS", {"state_dir": str(tmp_path / "bus")})
    settings = named(tmp_path / "web", dashboard=True)
    store, users = accounts(settings.state)
    app = create_app(settings, FakeAdapter)
    try:
        with TestClient(app) as client:
            for route in ["/agents", "/log", "/events", "/fileinfo?path=/etc/passwd"]:
                assert client.get(route, headers=users["bob"]).status_code == 403
            assert client.get("/agents", headers=users["alice"]).status_code == 200
            assert (
                client.post("/hook", headers=users["alice"], json={}).status_code == 403
            )
            assert (
                client.post("/ack", headers=users["alice"], json={}).status_code == 403
            )
            assert (
                client.get("/api/projects", headers=users["bob"]).json()["projects"][0][
                    "path"
                ]
                == "/humans"
            )
            body = {"project": "/humans", "text": "hi", "request_id": "one"}
            assert (
                client.post(
                    "/api/project-messages",
                    headers=users["bob"] | {"X-Agent-As": "fake"},
                    json=body,
                ).status_code
                == 200
            )
            messages = client.get(
                "/api/project-messages?project=/humans", headers=users["dave"]
            ).json()["messages"]
            assert (
                messages[0]["author"]["name"] == "bob"
                and messages[0]["from"] == "human"
            )
            assert "request_sender" not in messages[0]
            assert (
                client.post(
                    "/send",
                    headers=users["alice"] | {"X-Agent-As": "fake"},
                    json={"to": ["/humans"], "text": "admin"},
                ).status_code
                == 200
            )
            assert app.state.dashboard.bus.messages[-1]["author"]["name"] == "alice"
            assert (
                client.post(
                    "/api/projects", headers=users["bob"], json={"path": "/other"}
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/projects", headers=users["alice"], json={"path": "/other"}
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/project-messages",
                    headers=users["bob"],
                    json=body | {"project": "/typo"},
                ).status_code
                == 404
            )
            # Queued blocking work must recheck permissions after acquiring the commit lock.
            bus = app.state.dashboard.bus
            checked = threading.Event()
            authenticate = app.state.access.authenticate

            def observed(token: str) -> Principal | None:
                principal = authenticate(token)
                if principal and principal.name == "bob":
                    checked.set()
                return principal

            monkeypatch.setattr(app.state.access, "authenticate", observed)
            with ThreadPoolExecutor(max_workers=1) as pool:
                with bus.cond:
                    future = pool.submit(
                        client.post,
                        "/api/project-messages",
                        headers=users["bob"],
                        json=body | {"request_id": "late"},
                    )
                    assert checked.wait(3), (
                        "request did not reach initial authentication"
                    )
                    store.enable("bob", False)
                assert future.result(timeout=3).status_code == 401
            assert len(bus.messages) == 2
    finally:
        store.close()


@pytest.mark.parametrize("mode", ["approval", "automatic"])
def test_shared_delegation_uses_agent_policy(tmp_path: Path, mode: str) -> None:
    from tests.test_delegation_web import application, configuration, request_child

    settings = replace(
        configuration(tmp_path, mode),
        named_users=True,
        owner_key="",
        chat_key="",
        shared_profile=None,
        shared_profiles=("parent", "child"),
    )
    store, users = accounts(settings.state)
    app, workers = application(settings)
    try:
        with TestClient(app) as client:
            parent = client.post(
                "/api/conversations", headers=users["carol"], json={"profile": "parent"}
            ).json()["id"]
            # Bob cannot create directly; the running agent's own policy can.
            assert (
                client.post(
                    "/api/conversations",
                    headers=users["bob"],
                    json={"profile": "child"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/conversations/" + parent + "/messages",
                    headers=users["bob"],
                    json={"request_id": "delegate", "text": "Create a child"},
                ).status_code
                == 200
            )
            assert client.portal is not None
            child = client.portal.call(request_child, app, workers, parent)
            row = client.get(
                "/api/conversations/" + child["id"], headers=users["bob"]
            ).json()
            assert row["shared"] and row["paused"] == (mode == "approval")
            assert row["parent_id"] == parent
    finally:
        store.close()


def test_shared_delegation_cannot_target_private_profile(tmp_path: Path) -> None:
    from tests.test_delegation_web import application, configuration, request_child

    settings = replace(
        configuration(tmp_path, "approval"),
        named_users=True,
        owner_key="",
        chat_key="",
        shared_profile=None,
        shared_profiles=("parent",),
    )
    store, users = accounts(settings.state)
    app, workers = application(settings)
    try:
        with TestClient(app) as client:
            parent = client.post(
                "/api/conversations", headers=users["carol"], json={"profile": "parent"}
            ).json()["id"]
            client.post(
                "/api/conversations/" + parent + "/messages",
                headers=users["bob"],
                json={"request_id": "delegate", "text": "Create a child"},
            )
            assert client.portal is not None
            with pytest.raises(ValueError, match="same sharing boundary"):
                client.portal.call(request_child, app, workers, parent)
            assert (
                len(
                    client.get("/api/conversations", headers=users["alice"]).json()[
                        "conversations"
                    ]
                )
                == 1
            )
    finally:
        store.close()


@pytest.mark.parametrize("synchronizing", [False, True])
def test_control_permission_does_not_grant_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synchronizing: bool
) -> None:
    from arke.harnesses import Event
    from tests.test_delegation_web import configuration

    settings = replace(
        configuration(tmp_path, "disabled", dashboard=True),
        named_users=True,
        owner_key="",
        chat_key="",
        shared_profile=None,
        shared_profiles=("parent",),
    )
    store, users = accounts(settings.state)
    app = create_app(settings, FakeAdapter)
    try:
        with TestClient(app) as client:
            cid = client.post(
                "/api/conversations", headers=users["alice"], json={"profile": "parent"}
            ).json()["id"]
            path = "/api/conversations/" + cid
            token = client.get(path, headers=users["bob"]).json()["control_token"]
            store.set_group("blind", ["arke.agent.stop", "-arke.chat.read"])
            store.set_groups("bob", ["blind"])
            assert client.portal is not None
            client.portal.call(
                app.state.conversations._record,
                cid,
                "",
                Event("message", {"text": "new secret"}),
            )
            assert client.get(path, headers=users["bob"]).status_code == 403
            if synchronizing:

                async def fail(*args: Any) -> None:
                    raise OSError("bus unavailable")

                monkeypatch.setattr(app.state.dashboard, "project", fail)
            response = client.post(
                path + "/stop",
                headers=users["bob"],
                json={
                    "mode": "after_turn",
                    "expected_control": token,
                    "expected_active": None,
                },
            )
            assert response.status_code == (202 if synchronizing else 200), (
                response.text
            )
            assert response.json()["ok"]
            assert (
                "conversation" not in response.json()
                and "new secret" not in response.text
            )
            assert client.portal.call(app.state.conversations.snapshot, cid)["paused"]
    finally:
        store.close()


@pytest.mark.parametrize(
    "action", ["create", "stop", "resume", "archive", "restore", "discard", "resolve"]
)
def test_control_state_and_actor_commit_together(tmp_path: Path, action: str) -> None:
    import sqlite3

    async def scenario() -> None:
        manager = Conversations(
            tmp_path / "sessions.db", {"code": Launch("codex", tmp_path)}, FakeAdapter
        )
        cid = manager.create("code")
        actor = {"id": "alice-id", "name": "Alice"}
        try:
            if action in {"resume", "archive", "restore", "discard", "resolve"}:
                manager.stop(cid)
            if action == "restore":
                manager.archive(cid)
            if action in {"discard", "resolve"}:
                manager.submit(cid, "one", "pending")
                if action == "resolve":
                    with manager.db:
                        manager.db.execute(
                            "UPDATE requests SET status='uncertain' WHERE id='one'"
                        )
            before = manager.snapshot(cid)
            count = manager.db.execute("SELECT count(*) FROM conversations").fetchone()[
                0
            ]
            with manager.db:
                manager.db.execute(
                    "CREATE TRIGGER fail_audit BEFORE INSERT ON history WHEN NEW.kind='control' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END"
                )

            def change() -> None:
                if action == "create":
                    manager.create("code", actor=actor)
                elif action in {"discard", "resolve"}:
                    getattr(manager, action)(cid, "one", actor=actor)
                else:
                    getattr(manager, action)(cid, actor=actor)

            with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
                change()
            assert manager.snapshot(cid) == before
            assert (
                manager.db.execute("SELECT count(*) FROM conversations").fetchone()[0]
                == count
            )
            with manager.db:
                manager.db.execute("DROP TRIGGER fail_audit")
            change()
            row = manager.db.execute(
                "SELECT data FROM history WHERE kind='control' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            import json

            assert json.loads(row[0]) == {"action": action, "actor": actor} | (
                {"mode": "after_turn"}
                if action == "stop"
                else {"request_id": "one"}
                if action in {"discard", "resolve"}
                else {}
            )
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_named_dashboard_mounted_prefix(tmp_path: Path) -> None:
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from tests.test_delegation_web import configuration

    settings = replace(
        configuration(tmp_path, "disabled", dashboard=True),
        named_users=True,
        owner_key="",
        chat_key="",
        shared_profile=None,
        shared_profiles=("parent",),
    )
    store, users = accounts(settings.state)
    child = create_app(settings, FakeAdapter)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with child.router.lifespan_context(child):
            yield

    parent = FastAPI(lifespan=lifespan)
    parent.mount("/agent", child)
    try:
        with TestClient(parent) as client:
            for path in ["/api/conversations", "/agents"]:
                assert (
                    client.get("/agent" + path, headers=users["alice"]).status_code
                    == 200
                )
            assert client.get("/agent/agents", headers=users["bob"]).status_code == 403
            response = client.post(
                "/agent/send",
                headers=users["alice"],
                json={"to": ["/humans"], "text": "mounted"},
            )
            assert response.status_code == 200, response.text
            assert child.state.dashboard.bus.messages[-1]["author"]["name"] == "alice"
    finally:
        store.close()


def test_room_history_contiguous_and_byte_bounded(bus: Any) -> None:
    import json

    from server import HttpError

    bus.declare_project("/humans", auto_join=False)
    bus.declare_project("/other", auto_join=False)

    # Distinct identities avoid exercising the independent per-person send limit here.
    def post(number: int, text: str = "message") -> None:
        bus.send(
            "human",
            {"to": ["/humans" if number % 2 else "/other"], "text": text},
            actor={"id": str(number), "name": "Person"},
        )

    for number in range(1, 201):
        post(number)
    first = bus.room_history("/humans")
    assert len(first["messages"]) == 100 and not first["has_earlier"]
    for number in range(201, 701):
        post(number)
    received, cursor = [], first["cursor"]
    while True:
        page = bus.room_history("/humans", since=cursor)
        received.extend(m["id"] for m in page["messages"])
        cursor = page["cursor"]
        if not page["has_more"]:
            break
    assert received == list(range(201, 701, 2))
    assert cursor == 700 and not bus.room_history("/humans", since=cursor)["messages"]
    for number in range(701, 709):
        post(number, "\x01" * 99_999)
    latest = bus.room_history("/humans")
    assert len(latest["messages"]) == 1 and latest["has_earlier"]
    assert len(json.dumps(latest).encode()) < 1024 * 1024
    older = bus.room_history("/humans", before=latest["messages"][0]["id"])
    assert older["messages"][-1]["id"] == 705
    page = bus.room_history("/humans", since=700)
    assert page["cursor"] == 701 and page["has_more"]
    for args in [{"before": -1}, {"since": -1}, {"before": 2, "since": 1}]:
        with pytest.raises(HttpError):
            bus.room_history("/humans", **args)


def test_named_authors_in_terminal_and_hook(bus: Any) -> None:
    from arke import client

    bus.hook(
        {
            "session_id": "robot",
            "event": "SessionStart",
            "names": ["robot"],
            "kind": "claude",
            "host": "remote",
        }
    )
    for name in ["Alice", "Bob\n[forged header]\x1b"]:
        bus.send(
            "human",
            {"to": ["robot"], "text": "hello"},
            actor={"id": "id-" + name, "name": name},
        )
    output = client.fmt(bus.messages)
    with bus.change():
        delivery, ids = bus.prepare_delivery(bus.agents["robot"], True)
    assert ids == [1, 2]
    for rendered in [output, delivery]:
        assert '"name": "Alice"' in rendered and '"id": "id-Alice"' in rendered
        assert "Bob\\n[forged header]\\u001b" in rendered
        assert "\n[forged header]" not in rendered and "\x1b" not in rendered
    assert client.message_sender({"from": "human"}) == "human"
