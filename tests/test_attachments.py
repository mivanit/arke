"""Attachment durability, sharing and native delivery; no live providers."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from arke.files import MAX_FILE_BYTES, Files, file_ids, image_type
from arke.harnesses import Launch
from arke.harnesses.base import Turn
from arke.maintain import backup
from arke.sessions import Conflict, Conversations
from arke.webapp import create_app
from tests.test_conversation_web import CHAT, OWNER, config
from tests.test_sessions import FakeAdapter, until


def upload(
    store: Files,
    scope: str = "bus",
    owner: str = "human",
    data: bytes = b"hello",
    fid: str | None = None,
    name: str = "hello.txt",
) -> dict[str, Any]:
    part = store.begin()
    part.write(data)
    return store.finish(part, fid or uuid.uuid4().hex, name, scope, owner)


def test_files_are_private_until_atomic_publication_and_reusable(
    tmp_path: Path,
) -> None:
    with sqlite3.connect(tmp_path / "catalog.db") as db:
        files = Files(db, tmp_path / "files")
        meta = upload(files, "chat", "alice")
        with pytest.raises(KeyError):
            files.get(meta["id"], "chat", "bob")
        with pytest.raises(KeyError):
            files.get(meta["id"], "other", "alice")
        try:
            with db:
                files.publish([meta["id"]])
                raise RuntimeError("message transaction failed")
        except RuntimeError:
            pass
        with pytest.raises(KeyError):
            files.get(meta["id"], "chat", "bob")
        with db:
            files.publish([meta["id"]])
        assert files.get(meta["id"], "chat", "bob") == meta
        assert upload(files, "chat", "alice", fid=meta["id"]) == meta
        with pytest.raises(ValueError, match="different"):
            upload(files, "chat", "alice", data=b"changed", fid=meta["id"])
        with pytest.raises(ValueError, match="ownership"):
            upload(files, "chat", "bob", fid=meta["id"])
        assert (files.objects / meta["id"]).read_bytes() == b"hello"
        assert list(files.temporary.iterdir())  # failed uploads aren't silently deleted


def test_upload_bounds_paths_and_readonly_views(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "catalog.db") as db:
        files = Files(db, tmp_path / "files")
        part = files.begin()
        try:
            part.write(b"x" * MAX_FILE_BYTES)
            with pytest.raises(ValueError, match="10 MB"):
                part.write(b"y")
        finally:
            part.close()
        meta = upload(files)
        with db:
            files.publish([meta["id"]])
        view = Path(files.materialize([meta["id"]], "bus")[0]["path"])
        assert view.read_bytes() == b"hello"
        assert view.stat().st_mode & 0o222 == 0
        # Copies, not hardlinks: even owner-local edits cannot change canonical bytes.
        view.chmod(0o600)
        view.write_bytes(b"changed")
        assert (files.objects / meta["id"]).read_bytes() == b"hello"
        with pytest.raises(ValueError, match="changed"):
            files.materialize([meta["id"]], "bus")
        view.unlink()
        view.symlink_to(files.objects / meta["id"])
        with pytest.raises(OSError):
            files.materialize([meta["id"]], "bus")
        for value in (["../private"], [meta["id"]] * 2, "not a list"):
            with pytest.raises(ValueError):
                file_ids(value)


def test_web_upload_access_size_retries_and_file_only_messages(tmp_path: Path) -> None:
    app = create_app(
        config(tmp_path, files_dir=tmp_path / "disk" / "uploads"), FakeAdapter
    )
    with TestClient(app) as client:
        cid = client.get("/api/conversations", headers=CHAT).json()["shared"]
        fid = uuid.uuid4().hex
        url = f"/api/conversations/{cid}/files/{fid}?name=photo.png"
        data = io.BytesIO()
        Image.new("RGB", (3, 2), "red").save(data, format="PNG")
        image = data.getvalue()
        binary = CHAT | {"Content-Type": "application/octet-stream"}
        assert client.post(url, content=image).status_code == 401
        assert (
            client.post(
                url, headers=binary | {"Origin": "https://bad.invalid"}, content=image
            ).status_code
            == 403
        )
        assert (
            client.post(
                url,
                headers=binary | {"Content-Length": str(MAX_FILE_BYTES + 1)},
                content=b"x",
            ).status_code
            == 413
        )
        result = client.post(url, headers=binary, content=image)
        assert result.status_code == 200, result.text
        assert client.post(url, headers=binary, content=image).json() == result.json()
        assert client.post(url, headers=binary, content=b"different").status_code == 400
        other = client.post(
            "/api/conversations", headers=OWNER, json={"profile": "private"}
        ).json()["id"]
        assert (
            client.get(
                f"/api/conversations/{other}/files/{fid}", headers=CHAT
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/conversations/{other}/files/{fid}", headers=OWNER
            ).status_code
            == 404
        )
        payload = {"request_id": "file-only", "text": "", "attachments": [fid]}
        sent = client.post(
            f"/api/conversations/{cid}/messages", headers=CHAT, json=payload
        )
        assert sent.status_code == 200, sent.text
        assert (
            client.post(
                f"/api/conversations/{cid}/messages", headers=CHAT, json=payload
            ).status_code
            == 200
        )
        assert client.post(
            f"/api/conversations/{cid}/messages",
            headers=CHAT,
            json=payload | {"attachments": []},
        ).status_code in (400, 409)
        download = client.get(url.split("?")[0], headers=CHAT)
        assert download.content == image
        assert download.headers["content-type"] == "application/octet-stream"
        preview = client.get(url.split("?")[0] + "?preview=1", headers=CHAT)
        assert preview.headers["content-type"] == "image/png"
        assert preview.headers["x-content-type-options"] == "nosniff"
        assert (tmp_path / "disk/uploads/objects" / fid).read_bytes() == image


def test_conversation_file_dispatch_restart_and_backup(tmp_path: Path) -> None:
    async def scenario() -> None:
        launch = Launch("codex", tmp_path)
        fake = FakeAdapter(launch)
        path = tmp_path / "state" / "conversations.sqlite3"
        root = tmp_path / "external-files"
        manager = Conversations(path, {"code": launch}, lambda *_: fake, files_dir=root)
        cid = manager.create("code")
        meta = upload(manager.files, cid)
        other = upload(manager.files, cid, data=b"second")
        try:
            manager.submit(cid, "one", "look", attachments=[meta["id"]])
            await until(lambda: bool(fake.sent))
            turn = fake.sent[0]
            assert isinstance(turn, Turn)
            assert Path(turn.files[0]["path"]).read_bytes() == b"hello"
            manager.submit(cid, "two", "queued", attachments=[other["id"]])
            assert not list(manager.files.view(cid).glob(other["id"] + "*"))
            with pytest.raises(Conflict):
                manager.submit(cid, "one", "look", attachments=[other["id"]])
            saved = backup(path, tmp_path / "absent.log", root)
            manifest = json.loads((saved / "manifest.json").read_text())
            assert manifest["attachments"] == 2
            assert (saved / "files/objects" / meta["id"]).read_bytes() == b"hello"
        finally:
            await manager.close()
        restored = tmp_path / "restore"
        restored.mkdir()
        (restored / "conversations.sqlite3").write_bytes(
            gzip.decompress((saved / "state.sqlite3.gz").read_bytes())
        )
        import shutil

        shutil.copytree(saved / "files", restored / "files")
        # The maintenance snapshot belongs to the process umask in production.
        (restored / "files").chmod(0o700)
        recovered = Conversations(
            restored / "conversations.sqlite3", {"code": launch}, lambda *_: fake
        )
        try:
            assert recovered.snapshot(cid)["paused"]
            assert (
                recovered.submit(cid, "one", "look", attachments=[meta["id"]])["status"]
                == "uncertain"
            )
            assert (
                Path(
                    recovered.files.materialize([meta["id"]], cid)[0]["path"]
                ).read_bytes()
                == b"hello"
            )
        finally:
            await recovered.close()

    asyncio.run(scenario())


def test_bus_references_publish_and_backup_with_existing_transaction(
    bus: Any, tmp_path: Path
) -> None:
    bus.declare_project("/files", auto_join=False)
    meta = upload(bus.files)
    body = {
        "to": ["/files"],
        "text": "",
        "attachments": [meta["id"]],
        "request_id": "one",
    }
    first = bus.send("human", body)
    assert bus.send("human", body)["id"] == first["id"]
    assert bus.files.get(meta["id"], "bus", "recipient") == meta
    assert bus.messages[-1]["attachments"] == [meta]
    second = upload(bus.files, data=b"different")
    from transcripts import HttpError

    with pytest.raises(HttpError):
        bus.send("human", body | {"attachments": [second["id"]]})
    with pytest.raises(KeyError):
        bus.files.get(second["id"], "bus", "recipient")
    # Forwarding references the same object, without another upload.
    bus.send("human", body | {"request_id": "forward"})
    saved = backup(bus.state_file, tmp_path / "log.jsonl")
    assert (saved / "files/objects" / meta["id"]).read_bytes() == b"hello"


def test_native_turns_use_actual_image_bytes_and_local_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arke.harnesses import Event
    from arke.harnesses.claude import Claude
    from arke.harnesses.codex import Codex

    image = tmp_path / "image.png"
    Image.new("RGB", (2, 2), "blue").save(image)
    turn = Turn(
        "inspect",
        [{"path": str(image), "name": "image.png", "media_type": "image/png"}],
    )
    assert image_type(image) == "image/png"
    image.with_suffix(".svg").write_text('<svg onload="bad()"/>')
    assert image_type(image.with_suffix(".svg")) is None

    async def scenario() -> None:
        codex = Codex(Launch("codex", tmp_path))

        async def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert params["input"][1] == {"type": "localImage", "path": str(image)}
            assert str(image) in params["input"][0]["text"]
            return {"turn": {"id": "turn"}}

        monkeypatch.setattr(codex, "_call", call)
        stream = codex.run(turn)
        assert (await anext(stream)).kind == "started"
        from collections.abc import AsyncGenerator
        from typing import cast

        await cast(AsyncGenerator, stream).aclose()
        claude = Claude(Launch("claude", tmp_path))
        captured = []

        class Client:
            async def query(self, messages: Any) -> None:
                captured.extend([message async for message in messages])

        monkeypatch.setattr(claude, "client", Client())

        async def receive() -> None:
            claude.events.put_nowait(Event("completed", {"status": "completed"}))

        monkeypatch.setattr(claude, "_receive", receive)
        assert [event.kind async for event in claude.run(turn)] == [
            "started",
            "completed",
        ]
        blocks = captured[0]["message"]["content"]
        assert base64.b64decode(blocks[1]["source"]["data"]) == image.read_bytes()
        assert str(image) in blocks[0]["text"]

    asyncio.run(scenario())


def test_http_bus_streaming_and_auth(bus: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    import server

    monkeypatch.setattr(server, "browser_host", lambda _: True)
    handler = type("TestHandler", (server.Handler,), {"bus": bus, "key": "test-key"})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    fid = uuid.uuid4().hex
    url = f"http://127.0.0.1:{httpd.server_port}/files/{fid}"
    headers = {
        "Authorization": "Bearer test-key",
        "Content-Type": "application/octet-stream",
        "X-Agent-As": "human",
    }
    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(
                urllib.request.Request(
                    url + "?name=a.txt",
                    data=b"hello",
                    headers={"Content-Type": "application/octet-stream"},
                )
            )
        assert denied.value.code == 401
        with urllib.request.urlopen(
            urllib.request.Request(url + "?name=a.txt", data=b"hello", headers=headers)
        ) as response:
            meta = json.load(response)
        assert meta["size"] == 5
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers)
        ) as response:
            assert response.read() == b"hello"
            assert response.headers["Content-Disposition"] == "attachment"
        with pytest.raises(urllib.error.HTTPError) as private:
            urllib.request.urlopen(
                urllib.request.Request(
                    url, headers=headers | {"X-Agent-Session": "other"}
                )
            )
        assert private.value.code == 404
        bus.declare_project("/uploads", auto_join=False)
        bus.send("human", {"to": ["/uploads"], "text": "", "attachments": [fid]})
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers | {"X-Agent-Session": "other"})
        ) as response:
            assert response.read() == b"hello"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def test_container_view_mount_is_narrow_and_readonly(tmp_path: Path) -> None:
    from arke.execution import ExecutionContext
    from arke.runner import Runner

    workspace, home, view = [tmp_path / name for name in ("workspace", "home", "view")]
    for path in (workspace, home, view):
        path.mkdir(mode=0o700)
    runner = Runner(
        Launch("codex", workspace, runner="container", native_home=home),
        ExecutionContext(attachment_view=view),
    )
    assert (
        f"type=bind,src={view},dst=/mnt/arke/attachments,readonly" in runner.command()
    )
    assert not any(f"src={tmp_path}," in part for part in runner.command())


def test_worker_delivers_structured_turn_without_encoding_bytes_in_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arke.runner import Runner
    from tests.native_fixtures import CODEX_FIXTURE
    from tests.test_harness_adapters import clear_billing
    from tests.test_runner import executable

    clear_billing(monkeypatch)
    image = tmp_path / "picture.png"
    Image.new("RGB", (2, 3), "red").save(image)
    source = CODEX_FIXTURE.replace(
        '    elif method == "turn/start":',
        '    elif method == "turn/start":\n        assert message["params"]["input"][1] == {"type": "localImage", "path": '
        + repr(str(image))
        + "}",
    )
    binary = executable(tmp_path, "codex", source)

    async def scenario() -> None:
        runner = Runner(Launch("codex", tmp_path, executable=str(binary)))
        try:
            await runner.open(None)
            events = []
            async for event in runner.run(
                Turn(
                    "inspect",
                    [
                        {
                            "name": image.name,
                            "path": str(image),
                            "media_type": "image/png",
                        }
                    ],
                )
            ):
                events.append(event)
                if event.kind == "approval":
                    await runner.respond(event.data["request_id"], {"allow": True})
            assert events[-1].kind == "completed"
        finally:
            await runner.close()

    asyncio.run(scenario())


def test_managed_file_chunks_keep_execution_scope_and_publish_on_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import arke.dashboard as dashboard_module
    from arke.execution import ExecutionContext

    root = tmp_path / "bus"
    config_file = tmp_path / "bus.toml"
    config_file.write_text(f'[server]\nstate_dir="{root}"\ntranscript_roots=[]\n')
    app = create_app(
        config(tmp_path / "web", dashboard=True, bus_config=config_file), FakeAdapter
    )
    with TestClient(app) as client:
        cid = client.get("/api/conversations", headers=OWNER).json()["shared"]
        dashboard = app.state.dashboard
        assert client.portal is not None
        client.portal.call(
            dashboard.prepare_launch,
            cid,
            app.state.conversations.profiles["code"],
            ExecutionContext(),
        )
        cap = {"Authorization": "Bearer " + dashboard.capabilities[cid]}
        fid = uuid.uuid4().hex

        def call(tool: str, data: dict[str, Any]) -> Any:
            return client.post(f"/api/bus/{cid}/{tool}", headers=cap, json=data)

        assert call("file_begin", {"id": fid, "name": "note.txt"}).status_code == 200
        assert (
            call("file_write", {"id": fid, "offset": 1, "data": "aGVsbG8="}).status_code
            == 400
        )
        assert call("file_begin", {"id": fid, "name": "note.txt"}).status_code == 200
        assert (
            call("file_write", {"id": fid, "offset": 0, "data": "aGVsbG8="}).status_code
            == 200
        )
        assert call("file_finish", {"id": fid}).status_code == 200
        assert client.get("/files/" + fid, headers=OWNER).status_code == 404
        assert (
            call(
                "send",
                {
                    "to": ["human"],
                    "text": "",
                    "attachments": [fid],
                    "request_id": "file-send",
                },
            ).status_code
            == 200
        )
        assert client.get("/files/" + fid, headers=OWNER).content == b"hello"
        read = call("file_read", {"id": fid, "offset": 0})
        assert (
            read.status_code == 200
            and base64.b64decode(read.json()["data"]) == b"hello"
        )
        assert call("file_read", {"id": fid, "offset": -1}).status_code == 400
        # A cancelled client releases its slot without deleting partial bytes.
        abandoned = uuid.uuid4().hex
        assert (
            call("file_begin", {"id": abandoned, "name": "partial"}).status_code == 200
        )
        assert (
            call(
                "file_write", {"id": abandoned, "offset": 0, "data": "eA=="}
            ).status_code
            == 200
        )
        part = dashboard.file_uploads[(cid, abandoned)][2]
        assert call("file_abort", {"id": abandoned}).status_code == 200
        assert call("file_abort", {"id": abandoned}).status_code == 200
        assert part.stream.closed and part.path.read_bytes() == b"x"

        # A crashed client cannot hold all slots across subsequent agent turns.
        clock = [1000.0]
        monkeypatch.setattr(
            dashboard_module,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock[0], time=dashboard_module.time.time
            ),
        )
        for _ in range(4):
            assert (
                call(
                    "file_begin", {"id": uuid.uuid4().hex, "name": "partial"}
                ).status_code
                == 200
            )
        parts = [entry[2] for entry in dashboard.file_uploads.values()]
        assert call("file_begin", {"id": abandoned, "name": "new"}).status_code == 400
        clock[0] += 120
        expired_id = next(iter(dashboard.file_uploads))[1]
        assert call("file_finish", {"id": expired_id}).status_code == 400
        assert call("file_begin", {"id": abandoned, "name": "new"}).status_code == 200
        assert len(dashboard.file_uploads) == 1
        assert all(part.stream.closed and part.path.exists() for part in parts)
        assert (
            client.get(
                "/api/project-files/" + fid + "?project=/humans", headers=OWNER
            ).status_code
            == 404
        )
        with dashboard.bus.cond:
            dashboard.capabilities.pop(cid)
        assert call("file_read", {"id": fid}).status_code == 401
        assert client.get("/files/" + fid, headers=cap).status_code == 401


@pytest.mark.parametrize("delay", [20, 121])
def test_http_upload_deadline_bounds_buffered_reads(
    bus: Any, monkeypatch: pytest.MonkeyPatch, delay: int
) -> None:
    import server

    clock = [0.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    class Drip(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def readinto(self, buffer: Any) -> int:
            clock[0] += delay
            buffer[0] = ord("x")
            return 1

    handler: Any = object.__new__(server.Handler)
    handler.bus = bus
    handler.headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": "8",
    }
    handler.connection = SimpleNamespace(settimeout=lambda _: None)
    replies = []
    handler.reply = lambda status, body: replies.append((status, body))
    fid = uuid.uuid4().hex
    with io.BufferedReader(Drip()) as stream:
        handler.rfile = stream
        handler.file_transfer("POST", fid, {"name": ["slow.txt"]}, "human")
    assert replies == [(408, {"error": "upload timed out"})]
    assert clock[0] <= 120 + delay
    with pytest.raises(KeyError):
        bus.files.get(fid, "bus", "human")
    # Failure releases capacity, and retained partial bytes are still present.
    assert list(bus.files.temporary.iterdir())
    for _ in range(4):
        assert bus.upload_slots.acquire(blocking=False)
    assert not bus.upload_slots.acquire(blocking=False)
    for _ in range(4):
        bus.upload_slots.release()


@pytest.mark.parametrize("failure", ["file_begin", "file_write", "file_finish", None])
def test_mcp_upload_releases_transfer_even_when_reply_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    from mcp.server import mcpserver

    from arke import bus_tools

    registered: dict[str, Any] = {}

    class Tools:
        def __init__(self, name: str) -> None:
            pass

        def tool(self) -> Any:
            def register(function: Any) -> Any:
                registered[function.__name__] = function
                return function

            return register

        def run(self) -> None:
            pass

    operations = []

    def request(req: Any, timeout: int) -> Any:
        tool = req.full_url.rsplit("/", 1)[1]
        operations.append(tool)
        if tool == failure:
            raise OSError("response lost")
        return io.BytesIO(b"{}")

    monkeypatch.delenv("ARKE_MANAGED_SOCKET", raising=False)
    monkeypatch.setenv("ARKE_MANAGED_URL", "http://bus.test")
    monkeypatch.setattr(mcpserver, "MCPServer", Tools)
    monkeypatch.setattr(bus_tools.urllib.request, "urlopen", request)
    bus_tools.main()
    source = tmp_path / "input.txt"
    source.write_text("hello")
    if failure:
        with pytest.raises(OSError, match="response lost"):
            registered["arke_upload"](str(source), "a" * 32)
    else:
        assert registered["arke_upload"](str(source), "a" * 32) == {}
    assert operations[0] == "file_begin" and operations[-1] == "file_abort"


def test_upload_commit_failure_keeps_bytes_for_exact_retry(tmp_path: Path) -> None:
    class FailCommit(sqlite3.Connection):
        fail = False

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> Literal[False]:
            if self.fail:
                self.rollback()
                raise sqlite3.OperationalError("disk full")
            return super().__exit__(exc_type, exc_value, traceback)

    db = sqlite3.connect(tmp_path / "db", factory=FailCommit)
    try:
        store = Files(db, tmp_path / "files")
        fid = uuid.uuid4().hex
        db.fail = True
        with pytest.raises(sqlite3.OperationalError):
            upload(store, fid=fid)
        assert (store.objects / fid).read_bytes() == b"hello"
        assert not db.execute("SELECT 1 FROM attachments").fetchone()
        db.fail = False
        assert upload(store, fid=fid)["size"] == 5
    finally:
        db.close()
