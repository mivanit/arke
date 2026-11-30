"""Bounded private subprocess diagnostics; public errors never contain stderr."""

from __future__ import annotations

import asyncio
import logging
import re


class ExecutionFailure(RuntimeError):
    """A safe explanation suitable for a conversation's public error field."""


class StderrTail:
    def __init__(self) -> None:
        self.data = bytearray()
        self.task: asyncio.Task[None] | None = None

    def start(self, stream: asyncio.StreamReader | None) -> None:
        if stream is not None:
            self.task = asyncio.create_task(self._read(stream))

    def feed(self, text: str) -> None:
        self.data.extend(text.encode(errors="replace"))
        del self.data[:-8192]

    async def _read(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            self.data.extend(chunk)
            del self.data[:-8192]

    async def settle(self) -> None:
        # A descendant may retain stderr after the immediate process exits.
        if self.task is not None:
            await asyncio.wait({self.task}, timeout=0.1)

    def report(self, stage: str) -> None:
        if self.data:
            value = self.data.decode(errors="replace")
            value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
            value = "".join(c for c in value if c in "\n\t" or c.isprintable())
            logging.getLogger(__name__).warning(
                "%s diagnostics (private): %s", stage, value
            )

    async def close(self) -> None:
        await self.settle()
        if self.task is not None:
            self.task.cancel()
            done, _ = await asyncio.wait({self.task}, timeout=0.1)
            for task in done:
                if not task.cancelled():
                    task.exception()
