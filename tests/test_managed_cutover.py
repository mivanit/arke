"""Disposable legacy-bus cutover and stopped snapshot restore; no host services."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arke import server
from arke.harnesses import Launch
from arke.webapp import create_app
from arke.webconfig import WebConfig
from tests.test_sessions import FakeAdapter


def test_legacy_bus_cutover_and_snapshot_restore(tmp_path: Path) -> None:
    state = tmp_path / "bus"
    state.mkdir()
    key = tmp_path / "bus.key"
    key.write_text("b" * 43)
    key.chmod(0o600)
    config = tmp_path / "bus.toml"
    config.write_text(
        f"[server]\nstate_dir={json.dumps(str(state))}\nexperimental_require_key=true\nkey_file={json.dumps(str(key))}\ntranscript_roots=[]\n"
    )
    bus_config = server.BusConfig.from_file(config)
    old = server.Bus(state / "state.sqlite3", bus_config)
    message = {
        "to": ["terminal"],
        "text": "retained unread mail",
        "request_id": "stable-send",
    }
    try:
        with old.change():
            old.register(
                "terminal-session",
                {"names": ["terminal"], "host": "remote", "kind": "codex"},
            )
        receipt = old.send("human", message)
    finally:
        old.store.close()
    backup = tmp_path / "backup"
    shutil.copytree(state, backup)
    web = WebConfig(
        state=tmp_path / "conversations",
        owner_key="o" * 43,
        dashboard=True,
        bus_config=config,
        profiles={"code": Launch("codex", tmp_path)},
    )
    headers = {"Authorization": "Bearer " + "b" * 43, "X-Agent-As": "human"}
    app = create_app(web, FakeAdapter)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/agents", headers=headers).status_code == 200
        assert client.get("/api/conversations", headers=headers).status_code == 401
        duplicate = client.post("/send", headers=headers, json=message)
        assert duplicate.status_code == 200
        assert duplicate.json()["id"] == receipt["id"] and duplicate.json()["replayed"]
        bus = app.state.dashboard.bus
        assert bus.agents["terminal-session"]["inbox"]
        assert len([m for m in bus.messages if m["text"] == message["text"]]) == 1
        created = client.post(
            "/api/conversations",
            headers={"Authorization": "Bearer " + web.owner_key},
            json={"profile": "code"},
        )
        assert created.status_code == 200
        cid = created.json()["id"]
    # Reopening also proves normal shutdown released both database owners.
    app = create_app(web, FakeAdapter)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get(
            f"/api/conversations/{cid}",
            headers={"Authorization": "Bearer " + web.owner_key},
        )
        assert response.status_code == 200
        row = response.json()
        assert row["paused"] and row["active"] is None
    shutil.rmtree(state)
    shutil.copytree(backup, state)
    restored = server.Bus(state / "state.sqlite3", bus_config)
    try:
        assert restored.send("human", message)["id"] == receipt["id"]
        assert restored.agents["terminal-session"]["inbox"]
        assert not any(a.get("managed") for a in restored.agents.values())
    finally:
        restored.store.close()


@pytest.mark.skipif(
    not shutil.which("systemd-analyze"), reason="systemd verifier unavailable"
)
def test_managed_service_example_is_valid(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    source = root / "examples/systemd/arke-managed.service"
    unit = tmp_path / "arke-managed.service"
    unit.write_text(source.read_text().replace("%h/arke", str(root)))
    result = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(unit)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
