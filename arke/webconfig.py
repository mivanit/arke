"""Explicit startup configuration for the reusable web app; no import-time I/O."""

from __future__ import annotations

import ipaddress
import os
import secrets
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .delegation import Delegation, validate_delegation
from .harnesses import Launch


@dataclass(frozen=True)
class WebConfig:
    state: Path
    profiles: dict[str, Launch]
    owner_key: str
    chat_key: str = ""
    named_users: bool = False
    shared_profiles: tuple[str, ...] = ()
    host: str = "127.0.0.1"
    port: int = 7780
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")
    trusted_proxies: tuple[str, ...] = ()
    shared_profile: str | None = None
    dashboard: bool = False
    # Each chat credential sees only the single shared conversation. Dashboard access is owner-only.
    title: str = "Agent"
    bus_config: Path | None = None
    assets_dir: Path | None = None
    files_dir: Path | None = None
    # Paths that must never be mounted into a shared worker, including explicit
    # credential/config files outside the default state directory.
    protected_paths: tuple[Path, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)
    delegation: dict[str, Delegation] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.trusted_proxies, tuple):
            raise ValueError(  # noqa: TRY004 — configuration input
                "trusted_proxies must be a tuple of IP addresses or networks"
            )
        for proxy in self.trusted_proxies:
            try:
                if not isinstance(proxy, str):
                    raise ValueError  # noqa: TRY004 — configuration input
                network = ipaddress.ip_network(proxy)
                if network.prefixlen == 0:
                    raise ValueError
            except ValueError as error:
                raise ValueError(
                    "trusted_proxies must contain explicit IP addresses or networks, "
                    "not wildcard or all-address networks"
                ) from error


def private_key(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    info = path.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o077
        or info.st_uid != os.geteuid()
    ):
        raise ValueError(
            f"{path}: access key must be a private file owned by this user"
        )
    value = path.read_text().strip()
    if len(value) < 32 or len(value) > 128 or not value.isascii():
        raise ValueError(f"{path}: invalid access key")
    return value


def load(path: Path) -> WebConfig:
    path = path.resolve()
    data = tomllib.loads(path.read_text())
    web = data.get("web", {})

    def resolve(value: str) -> Path:
        return (path.parent / Path(value).expanduser()).resolve()

    state = resolve(web.get("state_dir", ".local/conversations"))
    profiles = {}
    delegation = {}
    for name, raw_values in data.get("profiles", {}).items():
        values: dict[str, Any] = dict(raw_values)
        policy = values.pop("delegation", None)
        if policy is not None:
            if not isinstance(policy, dict) or set(policy) - {
                "mode",
                "profiles",
                "max_children",
            }:
                raise ValueError(f"{name}: invalid delegation settings")
            targets = policy.get("profiles", [])
            if not isinstance(targets, list) or any(
                not isinstance(t, str) for t in targets
            ):
                raise ValueError(
                    f"{name}: delegation profiles must be an array of names"
                )
            delegation[name] = Delegation(**(policy | {"profiles": tuple(targets)}))
        if values.get("harness") not in ("claude", "codex"):
            raise ValueError(f"{name}: harness must be claude or codex")
        unknown = set(values) - {
            "harness",
            "cwd",
            "model",
            "instructions",
            "mcp_servers",
            "executable",
            "runner",
            "image",
            "native_home",
        }
        if unknown:
            raise ValueError(f"{name}: unknown settings: {', '.join(sorted(unknown))}")
        values["cwd"] = resolve(values["cwd"])
        values["native_home"] = (
            resolve(values["native_home"]) if values.get("native_home") else None
        )
        profiles[name] = Launch(**values)
        if profiles[name].runner not in ("local", "container"):
            raise ValueError(f"{name}: runner must be local or container")
    if not profiles:
        raise ValueError("configure at least one [profiles.NAME] launch profile")
    shared = web.get("shared_profile")
    if shared is not None and shared not in profiles:
        raise ValueError("shared_profile must name a configured profile")
    validate_delegation(delegation, profiles, shared)
    named = web.get("named_users", False)
    published = web.get("shared_profiles", [])
    if (
        type(named) is not bool
        or not isinstance(published, list)
        or any(not isinstance(p, str) or p not in profiles for p in published)
    ):
        raise ValueError(
            "named_users must be boolean and shared_profiles must name configured profiles"
        )
    if named and (shared or web.get("owner_key_file") or web.get("chat_key_file")):
        raise ValueError(
            "named_users replaces owner/chat keys and shared_profile; use shared_profiles"
        )
    if published and not named:
        raise ValueError("shared_profiles requires named_users")
    owner = (
        ""
        if named
        else private_key(
            resolve(web["owner_key_file"])
            if web.get("owner_key_file")
            else state / "owner.key"
        )
    )
    chat = (
        private_key(resolve(web["chat_key_file"])) if web.get("chat_key_file") else ""
    )
    if chat and (not shared or chat == owner):
        raise ValueError("chat access needs a shared_profile and a separate chat key")
    allowed = tuple(web.get("allowed_hosts", ["localhost", "127.0.0.1", "[::1]"]))
    if not allowed or "*" in allowed:
        raise ValueError(
            "list explicit allowed_hosts; wildcard hosts are not supported"
        )
    proxies = web.get("trusted_proxies", [])
    if not isinstance(proxies, list):
        raise ValueError(  # noqa: TRY004 — configuration input
            "trusted_proxies must be an array of IP addresses or networks"
        )
    port = int(web.get("port", 7780))
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    return WebConfig(
        state=state,
        profiles=profiles,
        delegation=delegation,
        owner_key=owner,
        chat_key=chat,
        named_users=named,
        shared_profiles=tuple(published),
        host=web.get("host", "127.0.0.1"),
        port=port,
        allowed_hosts=allowed,
        trusted_proxies=tuple(proxies),
        shared_profile=shared,
        dashboard=bool(web.get("dashboard", False)),
        title=web.get("title", "Agent"),
        bus_config=resolve(web["bus_config"]) if web.get("bus_config") else None,
        files_dir=resolve(web["files_dir"]) if web.get("files_dir") else None,
        assets_dir=(
            resolve(web.get("assets_dir", ".local/web"))
            if "assets_dir" in web or not web.get("bus_config")
            else None
        ),
        protected_paths=tuple(
            [path, state]
            + [
                resolve(web[key])
                for key in ("owner_key_file", "chat_key_file", "bus_config")
                if web.get(key)
            ]
        ),
    )
