"""Named human identities and flat permissions, independent of HTTP and the bus.

Tokens are opaque secrets; only their hashes are stored. File-owner administration
uses the CLI below. Human permissions govern direct controls, not agent tools.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PERMISSIONS = frozenset(
    {
        "arke.chat.read",
        "arke.chat.send",
        "arke.chat.private",
        "arke.agent.create",
        "arke.agent.interrupt",
        "arke.agent.stop",
        "arke.agent.resume",
        "arke.agent.approve",
        "arke.agent.shell",
        "arke.agent.archive",
        "arke.agent.queue",
        "arke.project.read",
        "arke.project.send",
        "arke.project.manage",
        "arke.dashboard.read",
        "arke.host.read",
    }
)
MEMBER = ("arke.chat.read", "arke.chat.send", "arke.project.read", "arke.project.send")
DEFAULT_GROUPS = {
    "member": MEMBER,
    "operator": (*MEMBER, "arke.agent.*"),
    "admin": ("arke.*",),
}


def validate_rules(rules: list[str]) -> tuple[str, ...]:
    for rule in rules:
        if not isinstance(rule, str):
            raise ValueError("permissions must be strings")  # noqa: TRY004 — configuration input
        node = rule.removeprefix("-")
        if node in PERMISSIONS:
            continue
        if node.endswith(".*") and any(p.startswith(node[:-1]) for p in PERMISSIONS):
            continue
        raise ValueError(f"unknown permission: {rule}")
    return tuple(dict.fromkeys(rules))


@dataclass(frozen=True)
class Principal:
    id: str
    name: str
    rules: tuple[str, ...]

    @property
    def actor(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name}

    def allows(self, permission: str, resource: str | None = None) -> bool:
        # Resource is reserved for future scoped grants. Never infer a grant from it.
        if permission not in PERMISSIONS:
            return False
        allowed = False
        for rule in self.rules:
            node = rule.removeprefix("-")
            if node == permission or (
                node.endswith(".*") and permission.startswith(node[:-1])
            ):
                if rule.startswith("-"):
                    return False
                allowed = True
        return allowed

    def capabilities(self) -> dict[str, bool]:
        return {p: self.allows(p) for p in sorted(PERMISSIONS)}


class Access:
    """One locked connection per process; SQLite serializes CLI/service writers."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS permission_groups (name TEXT PRIMARY KEY, rules TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memberships (user_id TEXT NOT NULL REFERENCES users(id), group_name TEXT NOT NULL REFERENCES permission_groups(name), PRIMARY KEY(user_id,group_name));
            CREATE TABLE IF NOT EXISTS tokens (digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS access_audit (seq INTEGER PRIMARY KEY, created REAL NOT NULL, action TEXT NOT NULL, subject TEXT NOT NULL);
        """)
        with self.db:
            for name, rules in DEFAULT_GROUPS.items():
                self.db.execute(
                    "INSERT OR IGNORE INTO permission_groups VALUES (?,?)",
                    (name, json.dumps(rules)),
                )

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _audit(self, action: str, subject: str) -> None:
        self.db.execute(
            "INSERT INTO access_audit(created,action,subject) VALUES (?,?,?)",
            (time.time(), action, subject),
        )

    @staticmethod
    def _name(name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", name):
            raise ValueError(
                "names must be 1-40 letters, digits, dot, underscore or dash"
            )

    def authenticate(self, token: str) -> Principal | None:
        if not 32 <= len(token) <= 128:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            # One SQL statement gives a consistent view of account and group changes.
            rows = self.db.execute(
                """
                SELECT u.id,u.name,g.rules FROM tokens t JOIN users u ON u.id=t.user_id
                LEFT JOIN memberships m ON m.user_id=u.id
                LEFT JOIN permission_groups g ON g.name=m.group_name
                WHERE t.digest=? AND u.enabled=1
            """,
                (digest,),
            ).fetchall()
            if not rows:
                return None
            return Principal(
                rows[0]["id"],
                rows[0]["name"],
                tuple(
                    rule
                    for row in rows
                    if row["rules"]
                    for rule in json.loads(row["rules"])
                ),
            )

    def users(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                dict(row)
                | {
                    "groups": [
                        r[0]
                        for r in self.db.execute(
                            "SELECT group_name FROM memberships WHERE user_id=? ORDER BY group_name",
                            (row["id"],),
                        )
                    ]
                }
                for row in self.db.execute("SELECT * FROM users ORDER BY name")
            ]

    def groups(self) -> dict[str, list[str]]:
        with self.lock:
            return {
                row[0]: json.loads(row[1])
                for row in self.db.execute(
                    "SELECT name,rules FROM permission_groups ORDER BY name"
                )
            }

    def set_group(self, name: str, rules: list[str]) -> None:
        self._name(name)
        checked = validate_rules(rules)
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO permission_groups VALUES (?,?) ON CONFLICT(name) DO UPDATE SET rules=excluded.rules",
                (name, json.dumps(checked)),
            )
            self._audit("set-group", name)

    def _user(self, name: str) -> str:
        row = self.db.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError("unknown user")
        return row[0]

    def _memberships(self, uid: str, groups: list[str]) -> None:
        if any(
            not self.db.execute(
                "SELECT 1 FROM permission_groups WHERE name=?", (g,)
            ).fetchone()
            for g in groups
        ):
            raise ValueError("unknown permission group")
        self.db.execute("DELETE FROM memberships WHERE user_id=?", (uid,))
        self.db.executemany(
            "INSERT INTO memberships VALUES (?,?)",
            [(uid, g) for g in dict.fromkeys(groups)],
        )

    def _token(self, uid: str) -> str:
        token = secrets.token_urlsafe(32)
        self.db.execute("DELETE FROM tokens WHERE user_id=?", (uid,))
        self.db.execute(
            "INSERT INTO tokens VALUES (?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), uid, time.time()),
        )
        return token

    def add_user(self, name: str, groups: list[str]) -> str:
        self._name(name)
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                raise ValueError("user already exists")
            uid = uuid.uuid4().hex
            self.db.execute("INSERT INTO users VALUES (?,?,1)", (uid, name))
            self._memberships(uid, groups)
            token = self._token(uid)
            self._audit("add-user", uid)
            return token

    def set_groups(self, name: str, groups: list[str]) -> None:
        with self.lock, self.db:
            uid = self._user(name)
            self._memberships(uid, groups)
            self._audit("set-groups", uid)

    def enable(self, name: str, enabled: bool) -> None:
        with self.lock, self.db:
            uid = self._user(name)
            self.db.execute(
                "UPDATE users SET enabled=? WHERE id=?", (int(enabled), uid)
            )
            self._audit("enable" if enabled else "disable", uid)

    def rotate(self, name: str) -> str:
        with self.lock, self.db:
            uid = self._user(name)
            token = self._token(uid)
            self._audit("rotate-token", uid)
            return token


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage Arke human accounts locally; tokens are printed once."
    )
    parser.add_argument("--state", type=Path, required=True, help="web state_dir")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("add-user", "set-groups"):
        sub = commands.add_parser(command)
        sub.add_argument("name")
        sub.add_argument("--group", action="append", default=[])
    for command in ("disable-user", "enable-user", "rotate-token"):
        commands.add_parser(command).add_argument("name")
    sub = commands.add_parser("set-group")
    sub.add_argument("name")
    sub.add_argument("--allow", action="append", default=[])
    sub.add_argument("--deny", action="append", default=[])
    commands.add_parser("users")
    commands.add_parser("groups")
    args = parser.parse_args()
    store = Access(args.state.resolve() / "access.sqlite3")
    try:
        match args.command:
            case "add-user":
                print(store.add_user(args.name, args.group or ["member"]))
            case "set-groups":
                store.set_groups(args.name, args.group)
            case "rotate-token":
                print(store.rotate(args.name))
            case "disable-user" | "enable-user":
                store.enable(args.name, args.command == "enable-user")
            case "set-group":
                store.set_group(
                    args.name, args.allow + ["-" + node for node in args.deny]
                )
            case "users":
                print(json.dumps(store.users(), indent=2))
            case "groups":
                print(json.dumps(store.groups(), indent=2))
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        store.close()


if __name__ == "__main__":
    main()
