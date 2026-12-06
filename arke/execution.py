"""Host-owned capabilities and lifetime notification for one managed execution.

This object is never configuration, persisted state, or worker protocol data.
Native adapters continue to operate independently of the conversation service.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ExecutionContext:
    conversation_id: str | None = None
    bus_call: Callable[[str, dict[str, Any]], Any] | None = field(
        default=None, repr=False
    )
    agent_call: Callable[[str, dict[str, Any]], Any] | None = field(
        default=None, repr=False
    )
    attachment_view: Path | None = None
    protected_paths: tuple[Path, ...] = ()
    on_failure: Callable[[], None] | None = field(default=None, repr=False)
    failure: Exception | None = field(default=None, init=False)

    def fail(self, error: Exception) -> None:
        if self.failure is None:
            self.failure = error
            if self.on_failure is not None:
                self.on_failure()
