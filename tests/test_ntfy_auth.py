"""Private notification credentials and real offline HTTP boundary checks."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
from collections.abc import Generator
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import server
from fastapi.testclient import TestClient

from arke import notifications, settings
from arke.webapp import create_app
from tests.test_conversation_web import OWNER, config
from tests.test_notifications import Delivery, message
from tests.test_sessions import FakeAdapter


def private_token(path: Path, value: str = "tk_fixture-only") -> Path:
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "contents",
    [b"", b" \n", b"tk_one\ntk_two", b"tk_one\rHeader: bad", b"tk_\xff", b"x" * 4097],
)
def test_invalid_token_contents_are_not_reported(
    tmp_path: Path, contents: bytes
) -> None:
    path = tmp_path / "token"
    path.write_bytes(contents)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="ASCII bearer"):
        settings.read_ntfy_token(str(path))


@pytest.mark.parametrize(
    "kind", ["missing", "public", "directory", "fifo", "wrong-owner", "empty-path"]
)
def test_token_requires_a_private_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    path = tmp_path / "token"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind not in ("missing", "empty-path"):
        private_token(path)
        if kind == "public":
            path.chmod(0o644)
        else:
            monkeypatch.setattr(settings.os, "geteuid", lambda: path.stat().st_uid + 1)
    with pytest.raises((OSError, ValueError)):
        settings.read_ntfy_token("" if kind == "empty-path" else str(path))


def test_token_paths_use_checkout_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    private_token(tmp_path / "token")
    assert settings.read_ntfy_token("token") == "tk_fixture-only"


@contextmanager
def configured_bus(
    tmp_path: Path,
    token_file: Path,
    *,
    url: str = "http://ntfy.test",
    legacy: bool = False,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Any]:
    path = tmp_path / "bus.toml"
    path.write_text(
        "[server]\nntfy_url="
        + json.dumps(url)
        + "\nntfy_token_file="
        + json.dumps(str(token_file))
        + "\nstate_dir="
        + json.dumps(str(tmp_path))
    )
    config = server.BusConfig.from_file(path)
    if legacy:
        monkeypatch.setattr(server, "SETTINGS", config.values)
        monkeypatch.setattr(server, "NTFY_URL", url)
        monkeypatch.setattr(server, "LOG_FILE", tmp_path / "log.jsonl")
    bus = server.Bus(tmp_path / "state.sqlite3", None if legacy else config)
    try:
        bus.declare_project("/room", auto_join=False)
        yield bus
    finally:
        bus.begin_shutdown()
        if bus.notifications.worker:
            bus.notifications.worker.join(timeout=3)
            assert not bus.notifications.worker.is_alive()
        bus.store.close()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("fault", ["missing", "public", "malformed", "fifo"])
def test_invalid_token_disables_only_notifications(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: bool,
    fault: str,
) -> None:
    token = tmp_path / "missing-token"
    if fault == "public":
        private_token(token).chmod(0o644)
    elif fault == "malformed":
        private_token(token, "tk_fixture-only\r\nInjected: header")
    elif fault == "fifo":
        os.mkfifo(token, 0o600)
    with configured_bus(tmp_path, token, legacy=legacy, monkeypatch=monkeypatch) as bus:
        post = Mock()
        monkeypatch.setattr(bus.notifications.opener, "open", post)
        assert bus.notifications.disabled
        bus.declare_project("/room", auto_join=False)
        payload = {"to": ["/room"], "text": "bus still works", "request_id": "once"}
        result = bus.send("human", payload)
        assert bus.send("human", payload)["id"] == result["id"]
        assert len(bus.messages) == 1
        assert bus.project_tree()[0]["ntfy_topic"] is None
        # Repair requires a restart: never silently send anonymously in the meantime.
        if token.exists():
            token.unlink()
        private_token(token)
        bus.send("human", {"to": ["/room"], "text": "still no publish"})
        post.assert_not_called()
        assert bus.notifications.worker is None
    output = capsys.readouterr().out
    assert "NTFY DISABLED" in output and "Bus messaging remains available" in output
    assert "tk_fixture-only" not in output


def test_disabled_ntfy_does_not_read_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reader = Mock(side_effect=AssertionError("disabled notifications read a token"))
    monkeypatch.setattr(server.settings, "read_ntfy_token", reader)
    with configured_bus(
        tmp_path, tmp_path / "missing", url="", monkeypatch=monkeypatch
    ) as bus:
        bus.send("human", {"to": ["/room"], "text": "works"})
        reader.assert_not_called()
        assert bus.notifications.worker is None
    assert "NTFY DISABLED" not in capsys.readouterr().out


@pytest.mark.parametrize("legacy", [False, True])
def test_bus_loads_token_once_and_keeps_it_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    path = private_token(tmp_path / "token")
    with configured_bus(tmp_path, path, legacy=legacy, monkeypatch=monkeypatch) as bus:
        called = threading.Event()
        requests = []

        def post(request: Any, timeout: int) -> Any:
            requests.append(request)
            called.set()
            return Mock()

        monkeypatch.setattr(bus.notifications.opener, "open", post)
        private_token(path, "tk_replacement")
        bus.send("human", {"to": ["/room"], "text": "notification"})
        assert called.wait(3)
        assert requests[0].get_header("Authorization") == "Bearer tk_fixture-only"
        assert "tk_fixture-only" not in json.dumps(bus.messages)
        assert "tk_fixture-only" not in json.dumps(bus.config.values)
        assert "tk_fixture-only" not in bus.config.log_file.read_text()
    with configured_bus(
        tmp_path, path, legacy=legacy, monkeypatch=monkeypatch
    ) as restarted:
        assert restarted.notifications._token == "tk_replacement"


@contextmanager
def http_fixture() -> Generator[
    tuple[str, list[tuple[str, str, str | None]], dict[str, str | int]]
]:
    calls: list[tuple[str, str, str | None]] = []
    response: dict[str, str | int] = {"status": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls.append((self.command, self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(int(response["status"]))
            if "location" in response:
                self.send_header("Location", str(response["location"]))
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, format: str, *args: Any) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: http.serve_forever(poll_interval=0.01), daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}", calls, response
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("cross_origin", [False, True])
def test_authenticated_publish_never_follows_redirects(
    status: int,
    cross_origin: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with (
        http_fixture() as (url, calls, response),
        http_fixture() as (other, other_calls, _),
    ):
        response.update(
            status=status, location=(other if cross_origin else url) + "/redirected"
        )
        notifier = notifications.Notifier(token="tk_fixture-only", token_url=url)
        finished = threading.Event()
        original = notifier.opener.open

        def tracked(request: Any, timeout: int) -> Any:
            try:
                return original(request, timeout=timeout)
            finally:
                finished.set()

        monkeypatch.setattr(notifier.opener, "open", tracked)
        try:
            notifier.publish(message("human"), url)
            assert finished.wait(3)
        finally:
            notifier.close()
            if notifier.worker:
                notifier.worker.join(timeout=3)
        assert calls == [("POST", "/arke-human", "Bearer tk_fixture-only")]
        assert other_calls == []
        output = capsys.readouterr().out
        assert f"HTTP {status}" in output and "tk_fixture-only" not in output


def test_credentials_never_follow_endpoint_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifier = notifications.Notifier(
        token="tk_fixture-only", token_url="http://first.test"
    )
    post = Mock()
    monkeypatch.setattr(notifier.opener, "open", post)
    notifier.publish(message("human"), "http://second.test")
    post.assert_not_called()
    assert notifier.worker is None


@pytest.mark.parametrize("status", [401, 403])
def test_authentication_errors_preserve_rate_limits_and_do_not_log_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    delivery = Delivery(monkeypatch, token="tk_fixture-only")
    try:
        delivery.fail = urllib.error.HTTPError(
            "http://ntfy.test/tk_fixture-only",
            status,
            "tk_fixture-only",
            Message(),
            None,
        )
        delivery.publish("human")
        delivery.wait(1)
        delivery.fail = None
        delivery.publish("human", "/room")
        delivery.advance(5)
        delivery.wait(2)
        delivery.advance(55)
        delivery.wait(3)
        delivery.publish("*")
        delivery.advance(3540)
        delivery.wait(4)
        assert all(
            call.get_header("Authorization") == "Bearer tk_fixture-only"
            for call in delivery.calls
        )
        assert {call.full_url.rsplit("/", 1)[-1] for call in delivery.calls} == {
            "arke",
            "arke-human",
            "arke-project-room",
        }
    finally:
        delivery.notifier.close()
        if delivery.notifier.worker:
            delivery.notifier.worker.join(timeout=3)
    output = capsys.readouterr().out
    assert f"HTTP {status}" in output and "tk_fixture-only" not in output


def test_two_buses_do_not_mix_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with (
        configured_bus(
            first, private_token(first / "token", "tk_first"), monkeypatch=monkeypatch
        ) as a,
        configured_bus(
            second,
            private_token(second / "token", "tk_second"),
            monkeypatch=monkeypatch,
        ) as b,
    ):
        for bus, token in ((a, "tk_first"), (b, "tk_second")):
            requests = []
            called = threading.Event()

            def post(
                request: Any,
                timeout: int,
                *,
                captured: list[Any] = requests,
                ready: threading.Event = called,
            ) -> Any:
                captured.append(request)
                ready.set()
                return Mock()

            monkeypatch.setattr(bus.notifications.opener, "open", post)
            bus.send("human", {"to": ["/room"], "text": "notify"})
            assert called.wait(3)
            assert requests[0].get_header("Authorization") == "Bearer " + token


@pytest.mark.parametrize(
    "url",
    [
        "ftp://ntfy.test",
        "http://user:secret@ntfy.test",
        "http://ntfy.test/?token=secret",
        "http://ntfy.test/#secret",
        "http://ntfy.test:bad",
        "http://ntfy.test/\nsecret",
    ],
)
def test_bad_authenticated_endpoint_is_disabled_without_logging_values(
    url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    notifier = notifications.Notifier(token="tk_fixture-only", token_url=url)
    assert notifier.disabled
    notifier.publish(message("human"), url)
    assert notifier.worker is None
    output = capsys.readouterr().out
    assert "NTFY DISABLED" in output
    assert "secret" not in output and "tk_fixture-only" not in output


@pytest.mark.parametrize("via_symlink", [False, True])
def test_shared_worker_cannot_mount_notification_token(
    tmp_path: Path, via_symlink: bool
) -> None:
    settings = config(tmp_path / "web", dashboard=True)
    token = private_token(settings.profiles["code"].cwd / "ntfy-token")
    if via_symlink:
        alias = tmp_path / "token-link"
        alias.symlink_to(token)
        token = alias
    bus_config = tmp_path / "bus.toml"
    bus_config.write_text(
        "[server]\nstate_dir="
        + json.dumps(str(tmp_path / "bus"))
        + "\nntfy_token_file="
        + json.dumps(str(token))
    )
    from dataclasses import replace

    with (
        pytest.raises(ValueError, match="overlaps private service state"),
        TestClient(create_app(replace(settings, bus_config=bus_config), FakeAdapter)),
    ):
        pass


def test_combined_app_survives_missing_notification_token(tmp_path: Path) -> None:
    from dataclasses import replace

    bus_config = tmp_path / "bus.toml"
    bus_config.write_text(
        "[server]\nstate_dir="
        + json.dumps(str(tmp_path / "bus"))
        + '\nntfy_url="http://ntfy.test"\nntfy_token_file='
        + json.dumps(str(tmp_path / "missing"))
    )
    app = create_app(
        replace(config(tmp_path / "web", dashboard=True), bus_config=bus_config),
        FakeAdapter,
    )
    with TestClient(app) as client:
        assert app.state.dashboard.bus.notifications.disabled
        assert client.portal is not None
        client.portal.call(
            lambda: app.state.dashboard.bus.declare_project("/room", auto_join=False)
        )
        assert client.get("/agents", headers=OWNER).status_code == 200
        assert (
            client.post(
                "/send",
                headers=OWNER | {"X-Agent-As": "human"},
                json={"to": ["/room"], "text": "still available"},
            ).status_code
            == 200
        )
