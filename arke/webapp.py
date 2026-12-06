"""Standalone conversation app and optional full dashboard, built from the same UI/API."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .access import Access, Principal
from .execution import ExecutionContext
from .files import (
    CHUNK,
    MAX_FILE_BYTES,
    FileTooLarge,
    file_id,
    filename,
    image_type,
    open_regular,
)
from .harnesses import Adapter, Launch
from .harnesses.base import native_data_paths, owner_native_paths
from .runner import Runner, validate_isolation
from .sessions import Conflict, Conversations
from .webconfig import WebConfig, load

if TYPE_CHECKING:
    from uvicorn import Config

HTTP_DRAIN_TIMEOUT = 5


def assets() -> Path:
    installed = Path(__file__).parent / "web"
    return installed if installed.is_dir() else Path(__file__).parent.parent / "web"


def shared_protected_paths(
    config: WebConfig,
    manager: Conversations,
    shared: str | None,
    protected: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Inventory known private native storage, including retired launch profiles."""
    paths = list(protected)
    # Also protect the current owner's native stores used by terminal agents.
    paths.extend(owner_native_paths(Path.cwd()))
    published = set(config.shared_profiles) | (
        {config.shared_profile} if config.chat_key else set()
    )
    for name, profile in config.profiles.items():
        if name not in published:
            paths.extend(native_data_paths(profile))
    for old in manager.db.execute(
        "SELECT id,profile,runner,native_home,native_roots,shared FROM conversations c "
        "WHERE (native_id IS NOT NULL OR EXISTS (SELECT 1 FROM requests r WHERE r.conversation=c.id))"
    ):
        # A legacy binding may have been owner-only. It is exempt only while
        # serving that legacy conversation, never when publishing named chats.
        if old["shared"] or (not config.named_users and old["id"] == shared):
            continue
        if old["profile"] in published:
            raise ValueError(
                "this profile has private native history; use a fresh shared profile and dedicated native_home"
            )
        if old["native_roots"] is not None:
            paths.extend(Path(value) for value in json.loads(old["native_roots"]))
        elif old["native_home"]:
            paths.append(Path(old["native_home"]))
        # Legacy local records never captured historical environment overrides.
        # Current native roots are protected above; do not invent past locations.
    return tuple(dict.fromkeys(path.resolve() for path in paths))


@asynccontextmanager
async def service_lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Own the service once. Mounting hosts explicitly enter this context.

    The HTTP server must bound its request drain before entering this shutdown;
    a child ASGI lifespan cannot stop a parent waiting forever on open streams.
    """
    if getattr(app.state, "service_running", False):
        raise RuntimeError("conversation service already has a lifetime owner")
    config: WebConfig = app.state.config
    if config.chat_key and (
        not config.shared_profile or config.chat_key == config.owner_key
    ):
        raise ValueError("chat access needs a shared profile and distinct credential")
    if config.named_users and (
        config.owner_key or config.chat_key or config.shared_profile
    ):
        raise ValueError("named_users replaces legacy web keys and shared_profile")
    if any(p not in config.profiles for p in config.shared_profiles):
        raise ValueError("shared_profiles must name configured profiles")
    if config.shared_profiles and not config.named_users:
        raise ValueError("shared_profiles requires named_users")
    shared_launch = (
        config.profiles.get(config.shared_profile) if config.shared_profile else None
    )
    if config.chat_key and shared_launch is None:
        raise ValueError("shared_profile must name a configured profile")
    for launch in config.profiles.values():
        if launch.runner not in ("local", "container"):
            raise ValueError("runner must be local or container")
        native_data_paths(launch)  # reject unused/misleading execution configuration
    for name in config.shared_profiles:
        validate_isolation(
            config.profiles[name],
            (
                config.state,
                config.files_dir or config.state / "files",
                *config.protected_paths,
            ),
        )
    if config.chat_key:
        assert shared_launch is not None
        validate_isolation(
            shared_launch,
            (
                config.state,
                config.files_dir or config.state / "files",
                *config.protected_paths,
            ),
        )
    manager = Conversations(
        config.state / "conversations.sqlite3",
        config.profiles,
        app.state.factory,
        files_dir=config.files_dir,
        delegation=config.delegation,
        shared_profile=config.shared_profile,
        shared_profiles=config.shared_profiles,
    )
    app.state.service_running = True
    app.state.conversations = manager
    app.state.shared = None
    app.state.dashboard = None
    app.state.access = None
    try:
        if config.named_users:
            app.state.access = Access(config.state / "access.sqlite3")
        protected = (config.state, manager.files.root, *config.protected_paths)
        if config.dashboard:
            from .dashboard import Dashboard

            # Acquire resources and resolve private bus paths, but start no
            # background work until sharing and mount validation have succeeded.
            app.state.dashboard = Dashboard(config, manager)
            protected += app.state.dashboard.protected_paths
        manager.protected_paths = protected
        if app.state.dashboard:
            manager.child_created = app.state.dashboard.child_created
        old_shared = manager.db.execute(
            "SELECT value FROM metadata WHERE key='shared_conversation'"
        ).fetchone()
        proposed_shared = old_shared[0] if old_shared else None

        def validate_launch(launch: Launch, context: ExecutionContext) -> Launch:
            paths = protected
            published = (config.chat_key and launch is shared_launch) or any(
                launch is config.profiles[p] for p in config.shared_profiles
            )
            if published:
                paths = shared_protected_paths(
                    config, manager, app.state.shared or proposed_shared, paths
                )
            if launch.runner == "container":
                try:
                    validate_isolation(launch, paths)
                except ValueError as exc:
                    if published:
                        raise ValueError(
                            f"shared mounts must be exclusive of private native history and service state: {exc}"
                        ) from exc
                    raise
            context.protected_paths = paths
            return launch

        # Validate before get_or_create_shared commits its new identity. Invalid
        # configuration can then be corrected without abandoning the database.
        for launch in config.profiles.values():
            validate_launch(launch, ExecutionContext())
        if config.shared_profile:
            app.state.shared = manager.get_or_create_shared(
                config.shared_profile, config.title
            )

        async def prepare_launch(
            cid: str, launch: Launch, context: ExecutionContext
        ) -> Launch:
            checked = validate_launch(launch, context)
            if app.state.dashboard:
                checked = await app.state.dashboard.prepare_launch(
                    cid, checked, context
                )
            return checked

        manager.prepare_launch = prepare_launch
        if app.state.dashboard:
            await app.state.dashboard.start()
        yield
    finally:
        if app.state.dashboard:
            app.state.dashboard.begin_shutdown()
        try:
            await manager.close()
        finally:
            try:
                if app.state.dashboard:
                    await app.state.dashboard.stop()
            finally:
                if app.state.access:
                    app.state.access.close()
                app.state.service_running = False


def create_app(
    config: WebConfig, factory: Callable[[Launch, ExecutionContext], Adapter] = Runner
) -> FastAPI:
    """Build the API; mounting hosts must explicitly enter service_lifespan(app)."""
    app = FastAPI(
        lifespan=service_lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.config = config
    app.state.factory = factory

    @app.middleware("http")
    async def boundary(request: Request, call_next: Callable[..., Any]) -> Response:
        host = request.headers.get("host", "")
        hostname = request.url.hostname or ""
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site", "")
        allowed = {h.lower().strip("[]") for h in config.allowed_hosts}
        if (
            hostname.lower() not in allowed
            or site not in ("", "same-origin", "none")
            or (origin is not None and origin != f"{request.url.scheme}://{host}")
        ):
            return JSONResponse(
                {"error": "open this interface at an allowed, same-origin address"},
                status_code=403,
            )
        # Bound bodies before parsing JSON. Streaming chunked uploads are bounded too.
        binary_upload = request.method == "POST" and re.search(
            r"/(?:api/conversations/[^/]+/files|files)/[a-f0-9]{32}$", request.url.path
        )
        if request.method not in ("GET", "HEAD") and not binary_upload:
            if (
                request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                return JSONResponse({"error": "use application/json"}, status_code=415)
            chunks = bytearray()
            async for chunk in request.stream():
                chunks.extend(chunk)
                if len(chunks) > 1_000_000:
                    return JSONResponse(
                        {"error": "request body too large"}, status_code=413
                    )
            request._body = bytes(chunks)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'",
            }
        )
        return response

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(FileTooLarge)
    async def oversized(request: Request, exc: FileTooLarge) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=413)

    @app.exception_handler(ValueError)
    async def invalid(request: Request, exc: ValueError) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(KeyError)
    async def missing(request: Request, exc: KeyError) -> Response:
        return JSONResponse({"error": "not found"}, status_code=404)

    if config.dashboard:
        from . import server
        from .bus_execution import BusBusy

        async def bus_error(request: Request, exc: Exception) -> Response:
            return JSONResponse(
                {"error": str(exc)},
                status_code=exc.status if isinstance(exc, server.HttpError) else 503,
            )

        app.add_exception_handler(server.HttpError, bus_error)
        app.add_exception_handler(BusBusy, bus_error)

    def role(
        request: Request,
        *,
        owner: bool = False,
        cid: str | None = None,
        permission: str = "arke.chat.read",
    ) -> str | Principal:
        if config.named_users:
            principal = identity(request)
            if not principal.allows(permission, cid):
                raise HTTPException(403, f"permission required: {permission}")
            if (
                cid
                and not app.state.conversations._row(cid)["shared"]
                and not principal.allows("arke.chat.private", cid)
            ):
                raise HTTPException(403, "private conversation")
            return principal
        headers = request.headers.getlist("authorization")
        scheme, _, token = (
            headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        )
        if (
            scheme.lower() == "bearer"
            and token
            and hmac.compare_digest(token.encode(), config.owner_key.encode())
        ):
            return "owner"
        if (
            not owner
            and config.chat_key
            and scheme.lower() == "bearer"
            and hmac.compare_digest(token.encode(), config.chat_key.encode())
        ):
            if cid is None or cid == app.state.shared:
                return "chat"
            raise HTTPException(
                403, "this credential only opens the shared conversation"
            )
        raise HTTPException(
            401, "owner key required" if owner else "access key required"
        )

    async def body(request: Request) -> dict[str, Any]:
        value = await request.json()
        if not isinstance(value, dict):
            raise ValueError("body must be an object")  # noqa: TRY004 — HTTP input validation
        json.dumps(value, ensure_ascii=False).encode()
        return value

    @app.get("/")
    async def index() -> Response:
        if config.dashboard:
            html = (
                (assets() / "console.html")
                .read_text()
                .replace('id="managed-link" hidden', 'id="managed-link"')
            )
            return Response(html, media_type="text/html")
        return FileResponse(assets() / "chat.html", media_type="text/html")

    @app.get("/chat/{asset}")
    async def chat_asset(asset: str) -> Response:
        if asset not in ("chat.js", "chat.css", "app.js", "auth.js", "projects.js"):
            raise HTTPException(404)
        return FileResponse(assets() / asset)

    @app.get("/conversations")
    @app.get("/chat")
    async def conversations_page() -> Response:
        return FileResponse(assets() / "chat.html", media_type="text/html")

    def actor(access: str | Principal) -> dict[str, str] | None:
        return access.actor if isinstance(access, Principal) else None

    def permits(access: str | Principal, permission: str) -> bool:
        return (
            access.allows(permission)
            if isinstance(access, Principal)
            else access == "owner"
        )

    def presented(row: dict[str, Any], access: str | Principal) -> dict[str, Any]:
        dashboard = app.state.dashboard
        if not permits(access, "arke.agent.shell"):
            row.pop("shell_command", None)
        row["synchronizing"] = bool(dashboard and row["id"] in dashboard.pending)
        for action in row["controls"]:
            permission = "arke.agent." + (
                "archive"
                if action == "restore"
                else "stop"
                if action == "stop_now"
                else action
            )
            if not permits(access, permission) or (
                action == "stop_now" and not permits(access, "arke.agent.interrupt")
            ):
                row["controls"][action] = {
                    "allowed": False,
                    "reason": "Permission required: " + permission,
                }
        if isinstance(access, Principal):
            row["permissions"] = access.capabilities()
        row["abilities"] = {
            "send": access == "chat" or permits(access, "arke.chat.send"),
            "interrupt": access == "chat" or permits(access, "arke.agent.interrupt"),
            "queue": permits(access, "arke.agent.queue"),
            "approve": permits(access, "arke.agent.approve"),
            "shell": permits(access, "arke.agent.shell"),
        }
        return row

    @app.get("/api/conversations")
    async def listing(
        request: Request, include_archived: bool = False
    ) -> dict[str, Any]:
        # Accounts may be project-only; opening a session is not itself a chat read.
        access = (
            role(request, permission="arke.chat.read")
            if not config.named_users
            else identity(request)
        )
        manager: Conversations = app.state.conversations
        rows = manager.list_conversations(
            include_archived=include_archived and permits(access, "arke.agent.archive")
        )
        if access == "chat":
            rows = [row for row in rows if row["id"] == app.state.shared]
        elif isinstance(access, Principal):
            rows = [
                row
                for row in rows
                if access.allows("arke.chat.read", row["id"])
                and (row["shared"] or access.allows("arke.chat.private", row["id"]))
            ]
        return {
            "conversations": [presented(row, access) for row in rows],
            "role": "user" if isinstance(access, Principal) else access,
            "user": actor(access),
            "permissions": access.capabilities()
            if isinstance(access, Principal)
            else {},
            "shared": app.state.shared,
            "title": config.title,
            "dashboard": config.dashboard
            and permits(access, "arke.dashboard.read")
            and permits(access, "arke.chat.private"),
            "projects": config.dashboard and permits(access, "arke.project.read"),
            "profiles": [
                {
                    "id": name,
                    "harness": p.harness,
                    "cwd": str(p.cwd),
                    "runner": p.runner,
                }
                for name, p in config.profiles.items()
                if name in config.shared_profiles
                or permits(access, "arke.chat.private")
            ]
            if permits(access, "arke.agent.create")
            else [],
        }

    def identity(request: Request) -> Principal:
        headers = request.headers.getlist("authorization")
        scheme, _, token = (
            headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        )
        principal = (
            app.state.access.authenticate(token) if scheme.lower() == "bearer" else None
        )
        if principal is None:
            raise HTTPException(401, "personal access token required")
        return principal

    @app.post("/api/conversations")
    async def create(request: Request) -> dict[str, Any]:
        access = role(request, owner=True, permission="arke.agent.create")
        data = await body(request)
        if (
            set(data) - {"profile", "name"}
            or not isinstance(data.get("profile"), str)
            or not isinstance(data.get("name", ""), str)
        ):
            raise ValueError("supply a profile and optional name")
        manager: Conversations = app.state.conversations
        if data["profile"] == config.shared_profile:
            raise ValueError(
                "the shared profile is reserved for its shared conversation"
            )
        if (
            config.named_users
            and data["profile"] not in config.shared_profiles
            and not permits(access, "arke.chat.private")
        ):
            raise HTTPException(403, "private profile")
        cid = manager.create(data["profile"], data.get("name", ""), actor=actor(access))
        return presented(manager.snapshot(cid), access)

    @app.get("/api/conversations/{cid}")
    async def snapshot(cid: str, request: Request) -> dict[str, Any]:
        access = role(request, cid=cid)
        return presented(app.state.conversations.snapshot(cid), access)

    @app.get("/api/conversations/{cid}/history")
    async def history(
        cid: str, request: Request, before: int | None = None
    ) -> dict[str, Any]:
        role(request, cid=cid)
        return app.state.conversations.history_page(cid, before)

    @app.get("/api/conversations/{cid}/history/{seq}")
    async def history_item(cid: str, seq: int, request: Request) -> dict[str, Any]:
        role(request, cid=cid)
        return app.state.conversations.history_item(cid, seq)

    @app.get("/api/conversations/{cid}/events")
    async def events(cid: str, request: Request) -> Response:
        role(request, cid=cid)
        manager: Conversations = app.state.conversations
        rt = manager._rt(cid)

        async def stream() -> AsyncIterator[str]:
            cursor: int | None = None
            previous: tuple[Any, ...] | None = None
            while not manager.closed:
                changed = rt.changed
                try:
                    current = role(request, cid=cid)
                except HTTPException:
                    yield "event: access_revoked\ndata: {}\n\n"
                    return
                signature = (rt.generation, rt.revision, current)
                if signature != previous:
                    previous = signature
                    snapshot = presented(
                        manager.snapshot(cid, history_limit=0), current
                    )
                    for field in ("history", "has_earlier", "history_mode"):
                        snapshot.pop(field)
                    tail = manager.history_tail(cid)
                    if cursor is None or tail != cursor:
                        snapshot.update(manager.history_page(cid, after=cursor or 0))
                        cursor = tail
                    yield f"id: {snapshot['revision']}\nevent: snapshot\ndata: {json.dumps(snapshot)}\n\n"
                try:
                    await asyncio.wait_for(
                        changed.wait(), 1 if config.named_users else 15
                    )
                    await asyncio.sleep(
                        0.05
                    )  # coalesce token bursts; no per-viewer queue
                except TimeoutError:
                    yield ": keepalive\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    active_uploads = 0

    async def receive_file(
        request: Request,
        store: Any,
        fid: str,
        scope: str,
        owner: str,
        authorize: Callable[[], Any],
        lock: Any = None,
    ) -> dict[str, Any]:
        nonlocal active_uploads
        file_id(fid)
        name = filename(request.query_params.get("name", ""))
        if (
            request.headers.get("content-type", "").split(";", 1)[0]
            != "application/octet-stream"
        ):
            raise HTTPException(415, "use application/octet-stream")
        length = request.headers.get("content-length")
        if length is not None and not 0 <= int(length) <= MAX_FILE_BYTES:
            raise HTTPException(413, "file exceeds 10 MB")
        if active_uploads >= 4:
            raise HTTPException(429, "too many concurrent uploads")
        active_uploads += 1
        upload = None
        try:
            upload = store.begin()
            async with asyncio.timeout(120):
                async for chunk in request.stream():
                    upload.write(chunk)
            if length is not None and upload.size != int(length):
                raise HTTPException(400, "incomplete upload; retry with the same ID")
            authorize()  # credentials/permissions may have changed during transfer
            with lock if lock is not None else nullcontext():
                return store.finish(upload, fid, name, scope, owner)
        except TimeoutError:
            raise HTTPException(
                408, "upload timed out; retry with the same ID"
            ) from None
        except OSError:
            raise HTTPException(
                503,
                "attachment storage unavailable; check disk space and permissions, then retry with the same ID",
            ) from None
        finally:
            active_uploads -= 1
            if upload is not None:
                with suppress(OSError):
                    upload.close()

    def download_file(
        store: Any, meta: dict[str, Any], preview: bool = False
    ) -> Response:
        path = store.objects / meta["id"]
        media = image_type(path) if preview else None

        def chunks() -> Any:
            with open_regular(path) as stream:
                while chunk := stream.read(CHUNK):
                    yield chunk

        return StreamingResponse(
            chunks(),
            media_type=media or "application/octet-stream",
            headers={
                "Content-Disposition": ("inline" if media else "attachment")
                + "; filename*=UTF-8''"
                + quote(meta["name"], safe=""),
                "Content-Length": str(meta["size"]),
            },
        )

    @app.post("/api/conversations/{cid}/files/{fid}")
    async def upload_file(cid: str, fid: str, request: Request) -> dict[str, Any]:
        def authorize() -> str | Principal:
            access = role(request, cid=cid, permission="arke.chat.send")
            if app.state.conversations._row(cid)["archived"]:
                raise HTTPException(409, "conversation is archived")
            return access

        access = authorize()
        return await receive_file(
            request,
            app.state.conversations.files,
            fid,
            cid,
            (actor(access) or {}).get("id", "human"),
            authorize,
        )

    @app.get("/api/conversations/{cid}/files/{fid}")
    async def get_file(cid: str, fid: str, request: Request) -> Response:
        access = role(request, cid=cid)
        store = app.state.conversations.files
        meta = store.get(fid, cid, (actor(access) or {}).get("id", "human"))
        return download_file(store, meta, request.query_params.get("preview") == "1")

    @app.post("/api/conversations/{cid}/messages")
    async def submit(cid: str, request: Request) -> dict[str, Any]:
        access = role(request, cid=cid, permission="arke.chat.send")
        data = await body(request)
        if config.named_users and data.get("interrupt"):
            role(request, cid=cid, permission="arke.agent.interrupt")
        if (
            set(data) - {"request_id", "text", "interrupt", "target", "attachments"}
            or type(data.get("interrupt", False)) is not bool
        ):
            raise ValueError("invalid message fields")
        return app.state.conversations.submit(
            cid,
            data.get("request_id"),
            data.get("text"),
            redirect=data.get("interrupt", False),
            target=data.get("target"),
            actor=actor(access),
            attachments=data.get("attachments", []),
        )

    def control_response(
        cid: str, request: Request, access: str | Principal
    ) -> Response:
        dashboard = app.state.dashboard
        synchronizing = bool(dashboard and cid in dashboard.pending)
        result: dict[str, Any] = {"ok": True, "id": cid, "synchronizing": synchronizing}
        # An accepted command is not a grant to read its resulting conversation.
        # Recheck after any awaited bus publication, which can outlive revocation.
        if config.named_users:
            try:
                access = role(request, cid=cid)
            except HTTPException:
                access = ""
        if access:
            result["conversation"] = presented(
                app.state.conversations.snapshot(cid), access
            )
        if synchronizing:
            result["message"] = (
                "Saved. Bus synchronization is pending; the service will retry."
            )
        return JSONResponse(result, status_code=202 if synchronizing else 200)

    @app.post("/api/conversations/{cid}/stop")
    @app.post("/api/conversations/{cid}/resume")
    @app.post("/api/conversations/{cid}/archive")
    @app.post("/api/conversations/{cid}/restore")
    async def lifecycle(cid: str, request: Request) -> Response:
        action = request.url.path.rsplit("/", 1)[-1]
        access = role(
            request,
            owner=True,
            cid=cid,
            permission="arke.agent." + ("archive" if action == "restore" else action),
        )
        data = await body(request)
        allowed = (
            {"expected_control", "mode", "expected_active"}
            if action == "stop"
            else {"expected_control"}
        )
        if set(data) - allowed or not isinstance(data.get("expected_control"), str):
            raise ValueError(
                "supply expected_control from the current conversation snapshot"
            )
        manager: Conversations = app.state.conversations
        if action == "stop":
            if config.named_users and data.get("mode") == "now":
                role(request, cid=cid, permission="arke.agent.interrupt")
            if (
                data.get("mode") not in ("after_turn", "now")
                or "expected_active" not in data
                or (
                    data["expected_active"] is not None
                    and not isinstance(data["expected_active"], str)
                )
            ):
                raise ValueError("supply mode and expected_active (request ID or null)")
            manager.stop(
                cid,
                mode=data["mode"],
                expected=data["expected_control"],
                active=data["expected_active"],
                actor=actor(access),
            )
        else:
            getattr(manager, action)(
                cid, expected=data["expected_control"], actor=actor(access)
            )
        dashboard = app.state.dashboard
        if dashboard:
            dashboard.pending[cid] = manager.control_token(cid)
            try:
                await dashboard.project(cid)
            except Exception:  # noqa: BLE001 — durable intent survives a failed bus publication
                return control_response(cid, request, access)
        return control_response(cid, request, access)

    @app.post("/api/conversations/{cid}/requests/{rid}/{action}")
    async def queued(
        cid: str, rid: str, action: str, request: Request
    ) -> dict[str, bool]:
        access = role(request, owner=True, cid=cid, permission="arke.agent.queue")
        manager: Conversations = app.state.conversations
        if action == "discard":
            manager.discard(cid, rid, actor=actor(access))
        elif action == "resolve":
            manager.resolve(cid, rid, actor=actor(access))
        else:
            raise HTTPException(404)
        return {"ok": True}

    @app.post("/api/conversations/{cid}/approvals/{aid}")
    async def approve(cid: str, aid: str, request: Request) -> dict[str, bool]:
        access = role(request, owner=True, cid=cid, permission="arke.agent.approve")
        data = await body(request)
        if set(data) - {"allow", "answers"} or (
            "allow" in data and type(data["allow"]) is not bool
        ):
            raise ValueError("invalid approval response")
        manager = app.state.conversations
        if human := actor(access):
            manager.audit(
                cid, "approval-attempt", human, approval_id=aid, allow=data.get("allow")
            )
        await manager.answer(cid, aid, data)
        if human := actor(access):
            manager.audit(cid, "approval-delivered", human, approval_id=aid)
        return {"ok": True}

    def legacy_authorize(request: Request, path: str) -> dict[str, str]:
        access = identity(request)
        # Full bus views include private agent metadata. Give them explicitly;
        # ordinary members use the bounded project/chat APIs instead.
        required = {"arke.dashboard.read", "arke.chat.private"}
        if request.method == "GET" and path in {
            "/agents",
            "/roster",
            "/projects",
            "/log",
            "/resolve",
            "/events",
            "/machine",
        }:
            pass
        elif request.method == "GET" and (
            path in {"/git", "/fileinfo", "/filesizes", "/horatio/history"}
            or path.startswith("/agents/")
        ):
            required.add("arke.host.read")
        elif request.method == "POST" and path == "/send":
            required.add("arke.project.send")
        elif request.method == "POST" and path == "/color":
            required.add("arke.project.manage")
        else:
            raise HTTPException(
                403, "this endpoint is reserved for machine credentials"
            )
        for permission in required:
            if not access.allows(permission):
                raise HTTPException(403, "permission required: " + permission)
        return access.actor

    @app.get("/api/projects")
    async def projects(request: Request) -> dict[str, Any]:
        role(request, owner=True, permission="arke.project.read")
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)

        def read() -> dict[str, Any]:
            with dashboard.bus.cond:
                access = role(request, owner=True, permission="arke.project.read")
                return {
                    "can_send": permits(access, "arke.project.send"),
                    "projects": [
                        p
                        for p in dashboard.bus.project_tree()
                        if p["path"] in dashboard.bus.declared_projects
                    ],
                }

        return await dashboard.execution.call(read)

    @app.post("/api/projects")
    async def declare_project(request: Request) -> dict[str, bool]:
        role(request, owner=True, permission="arke.project.manage")
        data = await body(request)
        if set(data) != {"path"} or not isinstance(data["path"], str):
            raise ValueError("supply a project path")
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)

        def declare() -> dict[str, bool]:
            with dashboard.bus.cond:
                role(request, owner=True, permission="arke.project.manage")
                dashboard.bus.declare_project(data["path"], auto_join=False)
                return {"ok": True}

        return await dashboard.execution.call(declare)

    @app.get("/api/project-messages")
    async def project_history(
        request: Request, project: str, before: int = 0, since: int | None = None
    ) -> dict[str, Any]:
        role(request, owner=True, permission="arke.project.read")
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)

        def read() -> dict[str, Any]:
            with dashboard.bus.cond:
                access = role(request, owner=True, permission="arke.project.read")
                return dashboard.bus.room_history(
                    project, before=before, since=since
                ) | {"can_send": permits(access, "arke.project.send")}

        return await dashboard.execution.call(read)

    @app.post("/api/project-messages")
    async def project_send(request: Request) -> dict[str, Any]:
        role(request, owner=True, permission="arke.project.send")
        data = await body(request)
        if (
            set(data) != {"project", "text", "request_id"}
            or not isinstance(data["project"], str)
            or not isinstance(data["request_id"], str)
            or not data["request_id"]
        ):
            raise ValueError("supply project, text and a stable request_id")
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)

        def send() -> dict[str, Any]:
            with dashboard.bus.cond:
                access = role(request, owner=True, permission="arke.project.send")
                if data["project"] not in dashboard.bus.declared_projects:
                    raise HTTPException(404)
                return dashboard.bus.send(
                    "human",
                    {
                        "to": [data["project"]],
                        "text": data["text"],
                        "request_id": data["request_id"],
                        "via": "console",
                    },
                    actor=actor(access),
                )

        return await dashboard.execution.call(send)

    @app.get("/api/project-files/{fid}")
    async def project_file(fid: str, project: str, request: Request) -> Response:
        access = role(request, owner=True, permission="arke.project.read")
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)
        with dashboard.bus.cond:
            if project not in dashboard.bus.declared_projects or not any(
                any(
                    t["kind"] == "project" and t["name"] == project
                    for t in message["to"]
                )
                and any(item["id"] == fid for item in message.get("attachments", []))
                for message in dashboard.bus.messages
            ):
                raise HTTPException(404)
            meta = dashboard.bus.files.get(
                fid,
                "bus",
                "user:" + access.id if isinstance(access, Principal) else "human",
            )
        return download_file(dashboard.bus.files, meta)

    def bus_file_access(request: Request) -> tuple[Any, str]:
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)
        if request.headers.get("X-Agent-Helper"):
            raise HTTPException(403, "helpers cannot transfer files")
        supplied = request.headers.getlist("authorization")
        machine = bool(
            dashboard.bus_key
            and len(supplied) == 1
            and hmac.compare_digest(
                supplied[0].encode(), ("Bearer " + dashboard.bus_key).encode()
            )
        )
        if machine:
            owner = request.headers.get("X-Agent-Session") or "human"
        elif config.named_users:
            principal = identity(request)
            for permission in (
                "arke.dashboard.read",
                "arke.chat.private",
                "arke.project.send"
                if request.method == "POST"
                else "arke.project.read",
            ):
                if not principal.allows(permission):
                    raise HTTPException(403, "permission required: " + permission)
            owner = "user:" + principal.id
        else:
            role(request, owner=True)
            owner = "human"
        return dashboard.bus, owner

    @app.post("/files/{fid}")
    async def bus_upload(fid: str, request: Request) -> dict[str, Any]:
        bus, owner = bus_file_access(request)
        return await receive_file(
            request,
            bus.files,
            fid,
            "bus",
            owner,
            lambda: bus_file_access(request),
            bus.cond,
        )

    @app.get("/files/{fid}")
    @app.get("/files/{fid}/meta")
    async def bus_download(fid: str, request: Request) -> Response:
        bus, owner = bus_file_access(request)
        with bus.cond:
            meta = bus.files.get(fid, "bus", owner)
        if request.url.path.endswith("/meta"):
            return JSONResponse(meta)
        return download_file(bus.files, meta)

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def legacy(path: str, request: Request) -> Response:
        dashboard = app.state.dashboard
        if dashboard is None:
            raise HTTPException(404)
        return await dashboard.request(
            request, role, body, legacy_authorize if config.named_users else None
        )

    return app


def server_config(config: WebConfig, app: FastAPI | None = None) -> Config:
    """Standalone serving policy; embedding hosts must also bound HTTP drain."""
    from uvicorn import Config

    return Config(
        app if app is not None else create_app(config),
        host=config.host,
        port=config.port,
        workers=1,
        proxy_headers=bool(config.trusted_proxies),
        forwarded_allow_ips=list(config.trusted_proxies),
        timeout_graceful_shutdown=HTTP_DRAIN_TIMEOUT,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run a standalone agent interface or the Arke dashboard"
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    from uvicorn import Server

    # Multiple workers must never race to own the same native conversation.
    Server(server_config(load(args.config))).run()


if __name__ == "__main__":
    main()
