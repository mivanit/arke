"""Best-effort ntfy delivery with bounded, per-topic burst summaries. Stdlib only."""

from __future__ import annotations

import hashlib
import http.client
import re
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SEND_GAP = 5.0  # At most 12 requests/minute across this bus, including failures.
MAX_TOPICS = 128
PREVIEW_BYTES = (
    2000  # Leave room for summary text under ntfy's default 4096-byte limit.
)


def project_topic(project: str) -> str:
    """Encode paths without confusing /a/b, /a_b, /a.b, or the legacy human topic."""
    name = re.sub(
        r"[^A-Za-z0-9-]", lambda m: f"_{ord(m[0]):02x}", project.removeprefix("/")
    )
    topic = "arke-project-" + name
    if len(topic) > 64:
        # _h cannot occur in the hex escapes above. Long names retain a readable prefix.
        topic = topic[:46] + "_h" + hashlib.sha256(project.encode()).hexdigest()[:16]
    return topic


@dataclass
class Pending:
    due: float
    interval: float
    count: int = 0
    title: str = ""
    text: str = ""
    priority: int = 1
    tag: str = ""
    latest_id: int = -1


class Notifier:
    """One lazy worker per bus; a slow endpoint never blocks message delivery."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.changed = threading.Condition()
        self.pending: dict[tuple[str, str], Pending] = {}
        self.next_send = 0.0
        self.closed = False
        self.worker: threading.Thread | None = None

    def publish(self, message: dict[str, Any], url: str, interval: float = 60) -> None:
        if not url:
            return
        targets = message["to"]
        kinds = {target["kind"] for target in targets}
        priority = 4 if "human" in kinds else 3 if "broadcast" in kinds else 1
        topics = {"arke-human" if "human" in kinds else "arke": priority}
        topics.update(
            (project_topic(target["name"]), 1)
            for target in targets
            if target["kind"] == "project"
        )
        title = f"{message['from']} -> " + ", ".join(t["name"] for t in targets)
        title = title[:200]
        raw = message["text"].encode()
        text = raw[:PREVIEW_BYTES].decode("utf-8", errors="ignore")
        if len(raw) > PREVIEW_BYTES:
            text += "\n[truncated; full message in Arke]"
        with self.changed:
            if self.closed:
                return
            now = self.clock()
            # Keep cooldowns even after sending; release idle slots once they expire.
            self.pending = {
                key: slot
                for key, slot in self.pending.items()
                if slot.count or slot.due > now
            }
            for topic, level in topics.items():
                key = (url.rstrip("/"), topic)
                slot = self.pending.get(key)
                if slot is None:
                    if len(self.pending) >= MAX_TOPICS:
                        continue  # Notification overload never becomes bus backpressure.
                    slot = self.pending[key] = Pending(now, interval)
                slot.count += 1
                slot.interval = interval
                # Concurrent sends can reach us in a different order after the bus commit.
                if message.get("id", 0) >= slot.latest_id:
                    slot.title, slot.text, slot.tag = title, text, message["mode"]
                    slot.latest_id = message.get("id", 0)
                slot.priority = max(slot.priority, level)
            if self.worker is None:
                self.worker = threading.Thread(
                    target=self._run, daemon=True, name="arke-ntfy"
                )
                self.worker.start()
            self.changed.notify_all()

    def close(self) -> None:
        """Drop unsent summaries; allow at most the current bounded HTTP call to finish."""
        with self.changed:
            self.closed = True
            self.pending.clear()
            self.changed.notify_all()

    def _run(self) -> None:
        while True:
            with self.changed:
                if self.closed:
                    return
                ready = [
                    (key, slot) for key, slot in self.pending.items() if slot.count
                ]
                if not ready:
                    self.changed.wait()
                    continue
                (url, topic), slot = min(
                    ready, key=lambda item: (item[1].due, -item[1].priority)
                )
                now = self.clock()
                delay = max(slot.due, self.next_send) - now
                if delay > 0:
                    self.changed.wait(min(delay, 60))
                    continue
                title, text = slot.title, slot.text
                if slot.count > 1:
                    title = f"{slot.count} messages - {topic}"
                    text = f"{slot.count} new messages. Latest: {slot.title}\n\n{text}"
                priority, tag = slot.priority, slot.tag
                slot.count, slot.priority = 0, 1
                # Message ordering is scoped to the pending batch, not past deliveries.
                slot.latest_id = -1
                slot.due = now + slot.interval
                self.next_send = now + SEND_GAP
            try:
                request = urllib.request.Request(
                    f"{url}/{topic}",
                    data=text.encode(),
                    method="POST",
                    headers={"Title": title, "Priority": str(priority), "Tags": tag},
                )
                urllib.request.urlopen(request, timeout=5).close()
            except (OSError, ValueError, http.client.HTTPException) as error:
                # No automatic retries or accumulated failure backlog.
                print(f"NTFY FAILED: {error}", flush=True)
