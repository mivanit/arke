"""Exercise the shipped server's proxy policy without network or native workers."""

from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from starlette.types import ASGIApp

from arke.webapp import create_app, server_config
from arke.webconfig import load
from tests.test_conversation_web import OWNER, config
from tests.test_sessions import FakeAdapter


@pytest.mark.parametrize(
    ("trusted", "peer", "expected"),
    [
        ((), "127.0.0.1", 403),
        (("127.0.0.1",), "127.0.0.1", 200),
        (("::1",), "::1", 200),
        (("10.20.0.0/24",), "10.20.0.5", 200),
        (("127.0.0.1",), "192.0.2.1", 403),
        (("10.20.0.0/24",), "10.21.0.5", 403),
    ],
)
def test_https_proxy_origin_and_peer_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trusted: tuple[str, ...],
    peer: str,
    expected: int,
) -> None:
    # Environment defaults must not widen the explicitly configured trust list.
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    settings = config(
        tmp_path, allowed_hosts=("arke.example.test",), trusted_proxies=trusted
    )
    policy = server_config(settings, create_app(settings, FakeAdapter))
    policy.load()
    with TestClient(
        cast(ASGIApp, policy.loaded_app),
        base_url="http://arke.example.test",
        client=(peer, 12345),
    ) as client:
        headers = OWNER | {
            "Origin": "https://arke.example.test",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "127.0.0.1",
            "Sec-Fetch-Site": "same-origin",
        }
        assert client.get("/chat").status_code == 200
        response = client.post(
            "/api/conversations", headers=headers, json={"profile": "private"}
        )
        assert response.status_code == expected
        # Trusting the proxy scheme must not bypass Host or Origin validation.
        for override in (
            {"Origin": "https://evil.example"},
            {"Host": "evil.example", "Origin": "https://evil.example"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert (
                client.post(
                    "/api/conversations",
                    headers=headers | override,
                    json={"profile": "private"},
                ).status_code
                == 403
            )
        assert (
            client.post(
                "/api/conversations",
                headers=OWNER | {"Origin": "http://arke.example.test"},
                json={"profile": "private"},
            ).status_code
            == 200
        )


def test_proxy_configuration_loads_from_toml(tmp_path: Path) -> None:
    path = tmp_path / "agent.toml"
    path.write_text(
        "[web]\nnamed_users = true\n"
        'trusted_proxies = ["127.0.0.1", "::1", "10.20.0.0/24"]\n'
        '[profiles.code]\nharness = "codex"\ncwd = "."\n'
    )
    assert load(path).trusted_proxies == ("127.0.0.1", "::1", "10.20.0.0/24")


@pytest.mark.parametrize(
    "value",
    [
        '"127.0.0.1"',
        '["*"]',
        '["0.0.0.0/0"]',
        '["::/0"]',
        '["proxy.example"]',
        '["10.20.0.1/24"]',
        "[123]",
        '[""]',
        "false",
    ],
)
def test_invalid_proxy_configuration_is_rejected(tmp_path: Path, value: str) -> None:
    path = tmp_path / "agent.toml"
    path.write_text(
        f"[web]\nnamed_users = true\ntrusted_proxies = {value}\n"
        '[profiles.code]\nharness = "codex"\ncwd = "."\n'
    )
    with pytest.raises(ValueError, match="trusted_proxies"):
        load(path)


@pytest.mark.parametrize("value", ["127.0.0.1", ("*",), ("::/0",), (123,)])
def test_embedding_configuration_also_validates_proxies(
    tmp_path: Path, value: Any
) -> None:
    with pytest.raises(ValueError, match="trusted_proxies"):
        config(tmp_path, trusted_proxies=value)
