"""Process ownership for native adapters, optionally behind a container boundary.

Only adapter commands/events and scoped host tool calls cross this connection. The
worker never receives web credentials or access to the conversation database.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import shlex
import signal
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from .diagnostics import ExecutionFailure, StderrTail
from .execution import ExecutionContext
from .harnesses import Event, Launch
from .harnesses.base import Turn, native_data_paths
from .harnesses.events import READ_BATCH, EventBuffer, event_buffer
from .wire import MAX_FRAME, encode_frame

WORKER_CLOSE_TIMEOUT = 22


def validate_isolation(launch: Launch, protected: Sequence[Path]) -> None:
    if launch.runner != "container":
        raise ValueError("shared chat requires runner = 'container'")
    if launch.native_home is None or not launch.native_home.is_dir():
        raise ValueError("container profiles need an existing dedicated native_home")
    workspace, home = launch.cwd.resolve(), launch.native_home.resolve()
    if Path.home().resolve().is_relative_to(home) or home in (
        Path.home().resolve() / ".codex",
        Path.home().resolve() / ".claude",
    ):
        raise ValueError("use a dedicated native_home, not the owner's existing home")
    if not workspace.is_dir():
        raise ValueError("workspace does not exist")
    if workspace.is_relative_to(home) or home.is_relative_to(workspace):
        raise ValueError("workspace and native_home must be separate directories")
    for mount in (workspace, home):
        for path in protected:
            path = path.resolve()
            if path.is_relative_to(mount) or mount.is_relative_to(path):
                raise ValueError(f"worker mount overlaps private service state: {path}")
        if "," in str(mount):
            raise ValueError("container mount paths cannot contain commas")
    if not launch.image or launch.image.startswith("-"):
        raise ValueError("configure a trusted worker image")


class Runner:
    """Adapter proxy with one owned process group/container and bounded shutdown."""

    def __init__(self, launch: Launch, context: ExecutionContext | None = None) -> None:
        self.launch = launch
        self.context = context if context is not None else ExecutionContext()
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.events: EventBuffer[Event] = event_buffer()
        self.failure: Exception | None = None
        self.callbacks: set[asyncio.Task[None]] = set()
        self.diagnostics = StderrTail()
        self.sequence = 0
        self.container: str | None = None
        self._closing: asyncio.Task[None] | None = None
        self._opened = False

    def shell_command(self) -> str | None:
        """Host-side convenience only; this never executes a browser command."""
        if (
            not self._opened
            or not self.container
            or self.process is None
            or self.process.returncode is not None
            or self.failure is not None
            or self._closing is not None
        ):
            return None
        return shlex.join(
            [
                "docker",
                "exec",
                "-it",
                "--workdir",
                "/workspace",
                self.container,
                "/bin/bash",
            ]
        )

    def command(self) -> list[str]:
        if self.launch.runner == "local":
            native_data_paths(self.launch)
            return [sys.executable, "-m", "arke.worker"]
        if self.launch.runner != "container":
            raise ValueError("runner must be local or container")
        validate_isolation(self.launch, self.context.protected_paths)
        assert self.launch.native_home is not None
        if self.context.attachment_view is not None:
            from .files import private_dir

            private_dir(self.context.attachment_view)
            if "," in str(self.context.attachment_view):
                raise ValueError(
                    "attachment directory cannot contain commas for a container mount"
                )
        self.container = "arke-worker-" + uuid.uuid4().hex
        return [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "-i",
            "--init",
            "--name",
            self.container,
            *(
                ["--label", f"dev.arke.conversation={self.context.conversation_id}"]
                if self.context.conversation_id
                else []
            ),
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=256m",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pids-limit=256",
            "--memory=2g",
            "--cpus=2",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "HOME=/home/agent",
            "--env",
            "CODEX_HOME=/home/agent/.codex",
            "--env",
            "CLAUDE_CONFIG_DIR=/home/agent/.claude",
            "--mount",
            f"type=bind,src={self.launch.cwd.resolve()},dst=/workspace",
            "--mount",
            f"type=bind,src={self.launch.native_home.resolve()},dst=/home/agent",
            *(
                [
                    "--mount",
                    f"type=bind,src={self.context.attachment_view},dst=/mnt/arke/attachments,readonly",
                ]
                if self.context.attachment_view
                else []
            ),
            "--workdir",
            "/workspace",
            "--entrypoint",
            "/app/.venv/bin/python",
            self.launch.image,
            "-m",
            "arke.worker",
        ]

    async def _write(self, value: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise ConnectionError("worker is not running")
        self.process.stdin.write(encode_frame(value))
        await self.process.stdin.drain()

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        if self.failure is not None:
            raise self.failure
        if method != "close" and self.events.failure is not None:
            raise self.events.failure
        self.sequence += 1
        number = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[number] = future
        try:
            await self._write({"id": number, "method": method, "params": params})
            return await future
        finally:
            self.pending.pop(number, None)

    async def _host_tool(self, message: dict[str, Any], namespace: str) -> None:
        callback = (
            self.context.bus_call if namespace == "bus" else self.context.agent_call
        )
        request, response = namespace + "_request", namespace + "_reply"
        try:
            if callback is None:
                raise ValueError(f"this worker has no {namespace} capability")
            # Dashboard owns any underlying thread operation through shutdown.
            # Agent operations stay on the conversation manager's event loop.
            result = callback(message["tool"], message["data"])
            if inspect.isawaitable(result):
                result = await result
            reply = {"result": result}
        except Exception as exc:  # noqa: BLE001 — forward failures across the worker boundary
            reply = {"error": str(exc)}
        try:
            encode_frame({response: message[request], **reply})
        except ValueError:
            reply = {"error": f"{namespace} result exceeds the worker protocol limit"}
        with contextlib.suppress(ConnectionError, BrokenPipeError):
            await self._write({response: message[request], **reply})

    async def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        failure: Exception = ConnectionError(
            "Worker connection ended; check the service log and worker installation."
        )
        batch = 0
        try:
            while line := await self.process.stdout.readline():
                if len(line) > MAX_FRAME:
                    raise ValueError("worker protocol message exceeds the frame limit")
                batch += 1
                if batch >= READ_BATCH:
                    batch = 0
                    await asyncio.sleep(0)
                value = json.loads(line)
                if "event" in value:
                    self.events.put_nowait(Event(**value["event"]))
                elif "failure" in value:
                    self.events.put_nowait(RuntimeError(value["failure"]))
                elif "bus_request" in value or "agent_request" in value:
                    namespace = "bus" if "bus_request" in value else "agent"
                    # A worker can use only its injected host capabilities.
                    if len(self.callbacks) >= 16:
                        await self._write(
                            {
                                namespace + "_reply": value[namespace + "_request"],
                                "error": "too many host tool requests",
                            }
                        )
                        continue
                    task = asyncio.create_task(self._host_tool(value, namespace))
                    self.callbacks.add(task)
                    task.add_done_callback(self.callbacks.discard)
                else:
                    future = self.pending.get(value.get("id"))
                    if future is not None and not future.done():
                        if "error" in value:
                            future.set_exception(RuntimeError(value["error"]))
                        else:
                            future.set_result(value.get("result"))
        except Exception as exc:  # noqa: BLE001 — forward failures across the worker boundary
            failure = exc
        finally:
            self.failure = failure
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure)
            self.events.fail(failure)
            if self._closing is None:
                await self.diagnostics.settle()
                self.diagnostics.report("worker connection")
                self.context.fail(failure)
                self._start_close()

    def _start_close(self) -> asyncio.Task[None]:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
            self._closing.add_done_callback(self._closed)
        return self._closing

    @staticmethod
    def _closed(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.getLogger(__name__).error("Worker cleanup failed: %s", error)

    async def open(self, native_id: str | None) -> str | None:
        try:
            result = await self._open(native_id)
            self._opened = True
            return result
        except FileNotFoundError:
            raise ExecutionFailure(
                "Worker executable is missing; check Python/Docker installation and the service PATH."
            ) from None
        except TimeoutError:
            await self.diagnostics.settle()
            self.diagnostics.report("worker startup timeout")
            raise ExecutionFailure(
                "Worker initialization timed out; check the service log, native login, and MCP configuration."
            ) from None
        except Exception:
            await self.diagnostics.settle()
            self.diagnostics.report("worker startup")
            raise

    async def _open(self, native_id: str | None) -> str | None:
        self.process = await asyncio.create_subprocess_exec(
            *self.command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=MAX_FRAME,
        )
        self.diagnostics.start(self.process.stderr)
        self.reader = asyncio.create_task(self._read())
        launch = {
            "harness": self.launch.harness,
            "cwd": "/workspace" if self.container else str(self.launch.cwd),
            "model": self.launch.model,
            "instructions": self.launch.instructions,
            "mcp_servers": self.launch.mcp_servers,
            "executable": self.launch.executable,
        }
        async with asyncio.timeout(90):
            return await self._call(
                "open",
                {
                    "launch": launch,
                    "native_id": native_id,
                    "bus": self.context.bus_call is not None,
                    "agent_tools": self.context.agent_call is not None,
                    # This is execution context, never an owner/chat profile setting.
                    "external_sandbox": self.container is not None,
                },
            )

    async def run(self, text: str | Turn) -> AsyncIterator[Event]:
        if self.events.failure is not None:
            raise self.events.failure
        if isinstance(text, Turn):
            try:
                async with asyncio.timeout(30):
                    capabilities = await self._call("capabilities", {})
            except RuntimeError:
                capabilities = None  # Older workers have no capability operation.
            if not isinstance(capabilities, list) or "attachments" not in capabilities:
                raise RuntimeError(
                    "This worker does not support attachments. Rebuild the worker "
                    "image (or update its Arke installation) and restart the agent. "
                    "The attachment turn was not submitted to the native agent."
                )
            files = [
                item
                | {
                    "path": str(Path("/mnt/arke/attachments") / Path(item["path"]).name)
                    if self.container
                    else item["path"]
                }
                for item in text.files
            ]
            await self._call("run", {"text": text.text, "files": files})
        else:
            await self._call("run", {"text": text})
        while True:
            event = await self.events.get()
            if isinstance(event, Exception):
                raise event
            yield event
            if event.kind == "completed":
                return

    async def interrupt(self) -> None:
        await self._call("interrupt", {})

    async def respond(self, request_id: str, answer: dict[str, Any]) -> None:
        await self._call("respond", {"request_id": request_id, "answer": answer})

    async def close(self) -> None:
        # A cancelled caller must not cancel the task that owns process cleanup.
        await asyncio.shield(self._start_close())

    async def _close(self) -> None:
        if self.process is None:
            return
        try:
            if self.process.returncode is None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(WORKER_CLOSE_TIMEOUT):
                        await self._call("close", {})
                        if self.process.stdin:
                            self.process.stdin.close()
                        await self.process.wait()
        finally:
            # Stop the process group, including tools left by the CLI, and reap
            # our owned worker. Orphaned descendants are reaped by the OS/init.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            removal_error = None
            try:
                async with asyncio.timeout(2):
                    await self.process.wait()
            except TimeoutError:
                removal_error = RuntimeError("could not confirm worker process exit")
            if self.container:
                cleanup = None
                try:
                    cleanup = await asyncio.create_subprocess_exec(
                        "docker",
                        "rm",
                        "-f",
                        self.container,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    async with asyncio.timeout(5):
                        _, stderr = await cleanup.communicate()
                    if cleanup.returncode and b"No such container" not in stderr:
                        detail = StderrTail()
                        detail.data.extend(stderr[-8192:])
                        detail.report("container removal")
                        removal_error = RuntimeError(
                            "could not confirm worker container removal"
                        )
                except TimeoutError:
                    assert cleanup is not None
                    cleanup.kill()
                    await cleanup.wait()
                    removal_error = RuntimeError("worker container removal timed out")
                except OSError:
                    removal_error = ExecutionFailure(
                        "Could not run Docker cleanup; check its installation and the service PATH"
                    )
            await self.diagnostics.close()
            if self.reader:
                self.reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.reader
            for task in list(self.callbacks):
                task.cancel()
            if self.callbacks:
                done, pending = await asyncio.wait(self.callbacks, timeout=1)
                for task in done:
                    if not task.cancelled():
                        task.exception()
                if pending:
                    removal_error = ExecutionFailure(
                        "Host tool cleanup could not be confirmed"
                    )
            if removal_error:
                raise removal_error
