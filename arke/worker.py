"""Private stdio adapter host. No HTTP server, web keys, or conversation database."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import struct
import sys
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .harnesses import Adapter, Launch, adapter
from .harnesses.base import SERVICE_MCP_SERVER, Turn
from .harnesses.events import READ_BATCH
from .wire import MAX_FRAME, PipeWriter, encode_frame

WORKER_SHUTDOWN_GRACE = 12.0


class WorkerShutdownTimeout(RuntimeError):
    """Executable bootstrap must exit without awaiting stuck task cancellation."""


async def serve() -> None:
    output = PipeWriter()
    await asyncio.get_running_loop().connect_write_pipe(
        lambda: output, sys.stdout.buffer
    )
    emit = output.send
    reader = asyncio.StreamReader(limit=MAX_FRAME)
    protocol = asyncio.StreamReaderProtocol(reader)
    await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
    native: Adapter | None = None
    turn: asyncio.Task[None] | None = None
    turn_finished = True
    tasks: set[asyncio.Task[None]] = set()
    replies: dict[int, asyncio.Future[Any]] = {}
    sequence = 0
    socket_server: asyncio.Server | None = None
    host_namespaces: set[str] = set()
    closing = False

    async def bus_connection(
        stream: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal sequence
        number = None
        try:
            peer = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid():
                raise PermissionError("bus socket belongs to another execution user")
            async with asyncio.timeout(30):
                message = json.loads(await stream.readline())
                namespace = message.get("namespace", "bus")
                if closing or namespace not in host_namespaces:
                    raise ValueError("this worker has no such host capability")
                sequence += 1
                number = sequence
                future = asyncio.get_running_loop().create_future()
                replies[number] = future
                await emit(
                    {
                        namespace + "_request": number,
                        "tool": message["tool"],
                        "data": message["data"],
                    }
                )
                result = await future
                response = {"result": result}
        except Exception as exc:  # noqa: BLE001 — forward failures across the worker boundary
            response = {"error": str(exc)[:8192]}
        finally:
            if number is not None:
                replies.pop(number, None)
        writer.write(encode_frame(response))
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def run(text: str | Turn) -> None:
        nonlocal turn_finished
        assert native is not None
        try:
            terminal = None
            async for event in native.run(text):
                if event.kind == "completed":
                    terminal = event
                else:
                    await emit({"event": asdict(event)})
            if terminal is None:
                raise ConnectionError("native stream ended without a turn result")
            # Native cleanup is finished. A following run may wait for the final
            # output flush, but must never overlap the previous native iterator.
            turn_finished = True
            await emit({"event": asdict(terminal)})
        except Exception as exc:  # noqa: BLE001 — forward failures across the worker boundary
            turn_finished = True
            await emit({"failure": str(exc)[:8192]})

    async def dispatch(value: dict[str, Any]) -> None:
        nonlocal native, turn, turn_finished, socket_server, closing
        try:
            method, params = value["method"], value["params"]
            result: Any = None
            if closing:
                raise RuntimeError("worker is stopping")
            if method == "capabilities":
                result = ["attachments"]
            elif method == "open":
                if native is not None:
                    raise RuntimeError("worker already opened")
                launch = Launch(
                    **(params["launch"] | {"cwd": Path(params["launch"]["cwd"])})
                )
                if SERVICE_MCP_SERVER in launch.mcp_servers:
                    raise ValueError(
                        "the service reserves the MCP server name arke_agents"
                    )
                if params.get("bus") or params.get("agent_tools"):
                    socket_path = "@arke-bus-" + uuid.uuid4().hex
                    socket_server = await asyncio.start_unix_server(
                        bus_connection, path="\0" + socket_path[1:], limit=MAX_FRAME
                    )
                    if params.get("bus") and "arke" in launch.mcp_servers:
                        raise ValueError(
                            "the dashboard reserves the MCP server name arke"
                        )
                    servers = dict(launch.mcp_servers)
                    if params.get("bus"):
                        host_namespaces.add("bus")
                        servers["arke"] = {
                            "command": sys.executable,
                            "args": ["-m", "arke.bus_tools"],
                            "env": {"ARKE_MANAGED_SOCKET": socket_path},
                        }
                    if params.get("agent_tools"):
                        host_namespaces.add("agent")
                        servers[SERVICE_MCP_SERVER] = {
                            "command": sys.executable,
                            "args": ["-m", "arke.agent_tools"],
                            "env": {"ARKE_AGENT_SOCKET": socket_path},
                        }
                    launch = replace(
                        launch,
                        mcp_servers=servers,
                    )
                external_sandbox = params.get("external_sandbox", False)
                if type(external_sandbox) is not bool:
                    raise ValueError("external_sandbox must be a boolean")
                native = adapter(
                    launch,
                    external_sandbox=external_sandbox,
                    service_tools="agent" in host_namespaces,
                )
                result = await native.open(params["native_id"])
            elif native is None:
                raise RuntimeError("worker has not opened")
            elif method == "run":
                if turn is not None and not turn.done():
                    if not turn_finished:
                        raise RuntimeError("a turn is already running")
                    await turn
                turn_finished = False
                turn = asyncio.create_task(
                    run(
                        Turn(params["text"], params["files"])
                        if params.get("files")
                        else params["text"]
                    )
                )
            elif method == "interrupt":
                await native.interrupt()
            elif method == "respond":
                await native.respond(params["request_id"], params["answer"])
            elif method == "close":
                closing = True
                others = [task for task in tasks if task is not asyncio.current_task()]
                for task in others:
                    task.cancel()
                await asyncio.gather(*others, return_exceptions=True)
                if turn is not None and not turn.done():
                    turn.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await turn
                await native.close()
                native = None
            else:
                raise ValueError("unknown worker operation")
            await emit({"id": value["id"], "result": result})
        except Exception as exc:  # noqa: BLE001 — forward failures across the worker boundary
            await emit({"id": value["id"], "error": str(exc)[:8192]})

    batch = 0
    try:
        while line := await reader.readline():
            if len(line) > MAX_FRAME:
                raise ValueError("worker protocol message exceeds the frame limit")
            batch += 1
            if batch >= READ_BATCH:
                batch = 0
                await asyncio.sleep(0)
            value = json.loads(line)
            if "bus_reply" in value or "agent_reply" in value:
                number = value.get("bus_reply", value.get("agent_reply"))
                future = replies.get(number)
                if future is not None and not future.done():
                    if "error" in value:
                        future.set_exception(RuntimeError(value["error"]))
                    else:
                        future.set_result(value["result"])
                continue
            task = asyncio.create_task(dispatch(value))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        closing = True

        async def cleanup() -> None:
            if socket_server is not None:
                socket_server.close()
                await socket_server.wait_closed()
            for task in tasks:
                task.cancel()
            if turn is not None:
                turn.cancel()
            await asyncio.gather(
                *tasks, *([turn] if turn else []), return_exceptions=True
            )
            if native is not None:
                await native.close()

        finalizing = asyncio.create_task(cleanup())
        try:
            done, _ = await asyncio.wait({finalizing}, timeout=WORKER_SHUTDOWN_GRACE)
            if not done:
                finalizing.cancel()
                raise WorkerShutdownTimeout("Worker cleanup exceeded its deadline")
            finalizing.result()
        finally:
            output.close()


async def owned_serve() -> None:
    """Executable-only fallback: never signal an embedding caller's group.

    Termination is inside the coroutine, before asyncio.run can wait indefinitely
    for cancellation-resistant native tasks. The supervisor receives close ACK
    before stdin EOF; a successful cleanup need not have exit code zero.
    """
    pid = os.getpid()
    owned = os.getpgrp() == pid and os.getsid(0) == pid
    try:
        await serve()
    except WorkerShutdownTimeout:
        if not owned:
            # Docker init may own our process group. Exit the worker so the
            # container namespace can be torn down, without signalling its group.
            os._exit(1)
        raise
    finally:
        if owned and os.getpgrp() == pid and os.getsid(0) == pid:
            os.killpg(pid, signal.SIGKILL)


def main() -> None:
    asyncio.run(owned_serve())


if __name__ == "__main__":
    main()
