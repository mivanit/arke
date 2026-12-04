"""Offline notification routing, bounded bursts, and failed endpoint behavior."""

from __future__ import annotations

import http.client
import re
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from arke import notifications


def message(*targets: str, text: str = "hello") -> dict[str, Any]:
    return {
        "from": "robot",
        "text": text,
        "mode": "notify",
        "to": [
            {
                "name": target,
                "kind": "project"
                if target.startswith("/")
                else "human"
                if target == "human"
                else "broadcast"
                if target == "*"
                else "agent",
            }
            for target in targets
        ],
    }


class Delivery:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, token: str = "") -> None:
        self.now = 1000.0
        self.notifier = notifications.Notifier(
            lambda: self.now, token=token, token_url="http://ntfy.test/base"
        )
        self.calls: list[Any] = []
        self.called = threading.Condition()
        self.fail: Exception | None = None

        def post(request: Any, timeout: int) -> Any:
            assert timeout == 5
            with self.called:
                failure = self.fail
                self.calls.append(request)
                self.called.notify_all()
            if failure is not None:
                raise failure
            return Mock()

        monkeypatch.setattr(self.notifier.opener, "open", post)

    def wait(self, count: int) -> None:
        with self.called:
            assert self.called.wait_for(lambda: len(self.calls) >= count, timeout=3)

    def advance(self, seconds: float) -> None:
        with self.notifier.changed:
            self.now += seconds
            self.notifier.changed.notify_all()

    def publish(
        self,
        *targets: str,
        text: str = "hello",
        interval: float = 60,
        summary_interval: float = 3600,
    ) -> None:
        self.notifier.publish(
            message(*targets, text=text),
            "http://ntfy.test/base/",
            interval,
            summary_interval=summary_interval,
        )


@pytest.fixture
def delivery(monkeypatch: pytest.MonkeyPatch) -> Generator[Delivery]:
    fixture = Delivery(monkeypatch)
    yield fixture
    fixture.notifier.close()
    if fixture.notifier.worker:
        fixture.notifier.worker.join(timeout=3)
        assert not fixture.notifier.worker.is_alive()


def test_topics_are_valid_distinct_and_stable() -> None:
    paths = [
        "/research",
        "/human",
        "/a/b",
        "/a_b",
        "/a.b",
        "/a-2fb",
        "/a_2fb",
        "/" + "long" * 100,
        "/" + "long" * 99 + "x",
    ]
    topics = [notifications.project_topic(path) for path in paths]
    assert topics[0] == "arke-project-research"
    assert topics[1] != "arke-human"
    assert len(set(topics)) == len(paths)
    assert all(re.fullmatch(r"[-_A-Za-z0-9]{1,64}", topic) for topic in topics)
    assert topics == [notifications.project_topic(path) for path in paths]


def test_exact_project_topics_and_global_summary(delivery: Delivery) -> None:
    delivery.publish("/team/child", "/other", "/other", "human")
    delivery.wait(1)
    assert delivery.calls[0].full_url.endswith("/arke-human")
    assert delivery.calls[0].get_header("Priority") == "4"
    delivery.advance(5)
    delivery.wait(2)
    delivery.advance(5)
    delivery.wait(3)
    assert {call.full_url for call in delivery.calls} == {
        "http://ntfy.test/base/arke-human",
        "http://ntfy.test/base/" + notifications.project_topic("/team/child"),
        "http://ntfy.test/base/arke-project-other",
    }
    assert all(call.get_header("Priority") == "1" for call in delivery.calls[1:])
    delivery.publish("*")
    delivery.advance(3590)
    delivery.wait(4)
    assert delivery.calls[-1].full_url.endswith("/arke")
    assert delivery.calls[-1].get_header("Priority") == "1"
    assert delivery.calls[-1].data == b"2 bus messages sent."
    assert all(call.get_header("Authorization") is None for call in delivery.calls)


def test_bursts_are_summarized_without_losing_the_last_message(
    delivery: Delivery,
) -> None:
    delivery.publish("human", text="first")
    delivery.wait(1)
    for i in range(100):
        delivery.publish("human", text=f"message {i}")
    assert len(delivery.calls) == 1
    slot = delivery.notifier.pending[("http://ntfy.test/base", "arke-human")]
    assert slot.count == 100 and slot.text == "message 99"
    delivery.advance(60)
    delivery.wait(2)
    assert delivery.calls[-1].data.decode().endswith("message 99")
    assert delivery.calls[-1].get_header("Title").startswith("100 messages")
    assert slot.count == 0


def test_summary_waits_an_hour_and_counts_without_reading_message_content(
    delivery: Delivery,
) -> None:
    # A global count needs neither names nor message text, even for broadcasts.
    for kind in ("agent", "broadcast", "agent"):
        delivery.notifier.publish({"to": [{"kind": kind}]}, "http://ntfy.test/base")
    slot = delivery.notifier.pending[("http://ntfy.test/base", "arke")]
    assert slot.count == 3 and slot.due == delivery.now + 3600
    assert (slot.title, slot.text, slot.tag) == ("", "", "")
    delivery.advance(3599)
    assert not delivery.calls
    delivery.advance(1)
    delivery.wait(1)
    request = delivery.calls[0]
    assert request.data == b"3 bus messages sent."
    assert request.get_header("Title") == "Arke activity"
    assert request.get_header("Priority") == "1"
    assert request.get_header("Tags") == ""
    # Idle hours produce no notifications, and new activity starts a full window.
    delivery.advance(7200)
    delivery.publish("robot", text="private content")
    slot = delivery.notifier.pending[("http://ntfy.test/base", "arke")]
    assert slot.due == delivery.now + 3600 and slot.count == 1
    assert len(delivery.calls) == 1
    delivery.advance(3600)
    delivery.wait(2)
    assert delivery.calls[-1].data == b"1 bus message sent."


def test_summary_can_be_disabled_without_disabling_human_or_project_alerts(
    delivery: Delivery,
) -> None:
    delivery.publish("robot", summary_interval=0)
    delivery.publish("*", summary_interval=0)
    assert delivery.notifier.worker is None and not delivery.notifier.pending
    delivery.publish("human", "/room", summary_interval=0)
    delivery.wait(1)
    delivery.advance(5)
    delivery.wait(2)
    assert {request.full_url.rsplit("/", 1)[-1] for request in delivery.calls} == {
        "arke-human",
        "arke-project-room",
    }
    assert ("http://ntfy.test/base", "arke") not in delivery.notifier.pending


def test_summary_uses_custom_interval_and_drops_failed_batches(
    delivery: Delivery,
) -> None:
    delivery.fail = OSError("offline")
    delivery.publish("robot", summary_interval=120)
    delivery.advance(120)
    delivery.wait(1)
    assert delivery.calls[0].data == b"1 bus message sent."
    delivery.fail = None
    # A new batch contains only new messages, including out-of-order IDs.
    for number in (3, 2):
        delivery.notifier.publish(
            message("robot") | {"id": number},
            "http://ntfy.test/base",
            summary_interval=120,
        )
    delivery.advance(119)
    assert len(delivery.calls) == 1
    delivery.advance(1)
    delivery.wait(2)
    assert delivery.calls[-1].data == b"2 bus messages sent."


def test_global_spacing_and_custom_topic_interval(delivery: Delivery) -> None:
    delivery.publish("human", interval=300)
    delivery.wait(1)
    delivery.publish("human", text="later", interval=300)
    delivery.publish("/room")
    assert len(delivery.calls) == 1
    delivery.advance(5)
    delivery.wait(2)
    assert delivery.calls[-1].full_url.endswith("/arke-project-room")
    assert (
        delivery.notifier.pending[("http://ntfy.test/base", "arke-human")].due == 1300
    )
    delivery.advance(295)
    delivery.wait(3)
    assert delivery.calls[-1].data == b"later"


def test_disabled_closed_and_overloaded_notifiers(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery.notifier.publish(message("/room"), "")
    assert delivery.notifier.worker is None and not delivery.notifier.pending
    monkeypatch.setattr(notifications, "MAX_TOPICS", 3)
    delivery.publish("human")
    delivery.wait(1)
    for i in range(1000):
        delivery.publish("/room-" + str(i))
    assert len(delivery.notifier.pending) == 3
    assert len(delivery.calls) == 1
    delivery.notifier.close()
    delivery.advance(1000)
    delivery.publish("human")
    assert not delivery.notifier.pending
    assert len(delivery.calls) == 1


def test_long_text_is_a_utf8_preview(delivery: Delivery) -> None:
    delivery.publish("human", text="🤖" * 20000)
    delivery.wait(1)
    body = delivery.calls[0].data
    assert len(body) < 4096
    assert body.decode().endswith("[truncated; full message in Arke]")


def test_concurrent_bus_sends_keep_the_newest_preview(delivery: Delivery) -> None:
    delivery.publish("human", text="first")
    delivery.wait(1)
    for number in (3, 2):
        delivery.notifier.publish(
            message("human", text=f"message {number}") | {"id": number},
            "http://ntfy.test/base/",
        )
    delivery.advance(60)
    delivery.wait(2)
    assert delivery.calls[-1].data.decode().endswith("message 3")
    assert delivery.calls[-1].get_header("Title").startswith("2 messages")


@pytest.mark.parametrize("older_ids", [(2,), (1, 2), (2, 1)])
def test_late_messages_start_a_fresh_preview_batch(
    delivery: Delivery, older_ids: tuple[int, ...]
) -> None:
    delivery.notifier.publish(
        message("human", text="already notified") | {"id": 3},
        "http://ntfy.test/base/",
    )
    delivery.wait(1)
    for number in older_ids:
        delivery.notifier.publish(
            message("human", text=f"late message {number}")
            | {"id": number, "from": f"robot-{number}", "mode": "board"},
            "http://ntfy.test/base/",
        )
    delivery.advance(60)
    delivery.wait(2)
    last = delivery.calls[-1]
    assert last.data.decode().endswith("late message 2")
    assert "already notified" not in last.data.decode()
    assert last.get_header("Tags") == "board"
    if len(older_ids) == 1:
        assert last.get_header("Title") == "robot-2 -> human"
    else:
        assert last.get_header("Title").startswith("2 messages")
        assert "Latest: robot-2 -> human" in last.data.decode()


def test_failure_has_no_retry_backlog(
    delivery: Delivery, capsys: pytest.CaptureFixture[str]
) -> None:
    delivery.fail = OSError("endpoint unavailable")
    delivery.publish("human")
    delivery.wait(1)
    delivery.advance(1000)
    delivery.notifier.close()
    assert delivery.notifier.worker is not None
    delivery.notifier.worker.join(timeout=3)
    assert len(delivery.calls) == 1
    assert "NTFY FAILED" in capsys.readouterr().out


@pytest.mark.parametrize(
    "failure",
    [
        http.client.BadStatusLine("not an HTTP response"),
        http.client.LineTooLong("status line"),
        http.client.RemoteDisconnected("connection closed"),
    ],
)
def test_protocol_failure_does_not_stop_later_notifications(
    delivery: Delivery, failure: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    delivery.fail = failure
    delivery.publish("human", text="failed")
    delivery.wait(1)
    delivery.fail = None
    delivery.publish("human", text="after recovery")
    # Recovery still obeys the per-topic interval and never retries the failed batch.
    assert len(delivery.calls) == 1
    delivery.advance(60)
    delivery.wait(2)
    assert delivery.calls[-1].data == b"after recovery"
    assert delivery.notifier.worker is not None
    assert delivery.notifier.worker.is_alive()
    assert "NTFY FAILED" in capsys.readouterr().out


@pytest.mark.parametrize("summary_interval", [0, 3600, 7200])
def test_bus_uses_its_endpoint_and_deduplicates_retries(
    bus: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    summary_interval: int,
) -> None:
    from server import BusConfig

    config = tmp_path / "bus.toml"
    config.write_text(
        '[server]\nntfy_url="http://serverus:2586"\nntfy_interval=120\n'
        f"ntfy_summary_interval={summary_interval}\n"
    )
    bus._config = BusConfig.from_file(config)
    sent = Mock()
    monkeypatch.setattr(bus.notifications, "publish", sent)
    bus.declare_project("/research", auto_join=False)
    payload = {"to": ["/research"], "text": "hello", "request_id": "once"}
    bus.send("human", payload)
    bus.send("human", payload)
    sent.assert_called_once_with(
        bus.messages[0], "http://serverus:2586", 120, summary_interval=summary_interval
    )
    room = next(row for row in bus.project_tree() if row["path"] == "/research")
    assert room["ntfy_topic"] == "arke-project-research"
    # Disabled buses never advertise a notification topic.
    bus._config = None
    assert bus.project_tree()[0]["ntfy_topic"] is None
