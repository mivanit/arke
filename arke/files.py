"""Immutable, service-owned attachments. No HTTP, provider, or cleanup policy.

The caller serializes database access with its existing service lock. Uploads are
streamed into private temporary files; only complete, fsynced objects enter the
catalog. Publication is part of the caller's message transaction. No retention
job deletes uploads, including unreferenced uploads and interrupted partials.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 10_000_000
MAX_ATTACHMENTS = 10
CHUNK = 64 * 1024


class FileTooLarge(ValueError):
    pass


def file_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("invalid attachment ID")
    return value


def file_ids(values: Any) -> list[str]:
    if not isinstance(values, list) or len(values) > MAX_ATTACHMENTS:
        raise ValueError(
            f"attachments must be a list of at most {MAX_ATTACHMENTS} file IDs"
        )
    ids = [file_id(value) for value in values]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate attachment ID")
    return ids


def filename(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode()) > 255
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or "/" in value
        or "\\" in value
        or value in (".", "..")
    ):
        raise ValueError("filename must be a plain name of 1 to 255 UTF-8 bytes")
    return value


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError(
            f"attachment directory must be private, owned by this user, and not a symlink: {path}"
        )
    return path


def open_regular(path: Path) -> io.BufferedReader:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("attachment must be a regular file")
    return io.BufferedReader(io.FileIO(fd, "r", closefd=True))


class Upload:
    def __init__(self, root: Path) -> None:
        fd, name = tempfile.mkstemp(dir=root, prefix="upload-")
        self.path = Path(name)
        self.stream = os.fdopen(fd, "wb")
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> None:
        if self.size + len(data) > MAX_FILE_BYTES:
            raise FileTooLarge("file exceeds 10 MB (10000000 bytes)")
        self.stream.write(data)
        self.size += len(data)
        self.digest.update(data)

    def close(self) -> None:
        if not self.stream.closed:
            try:
                self.stream.flush()
                os.fsync(self.stream.fileno())
            finally:
                self.stream.close()


class Files:
    def __init__(self, db: sqlite3.Connection, root: Path) -> None:
        self.db = db
        self.root = private_dir(root.absolute())
        self.objects = private_dir(self.root / "objects")
        self.temporary = private_dir(self.root / "temporary")
        self.views = private_dir(self.root / "views")
        db.execute("""CREATE TABLE IF NOT EXISTS attachments (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
            sha256 TEXT NOT NULL, scope TEXT NOT NULL, owner TEXT NOT NULL,
            published INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
        )""")
        db.commit()
        sync_dir(self.root)
        sync_dir(self.root.parent)

    def begin(self) -> Upload:
        return Upload(self.temporary)

    def finish(
        self, upload: Upload, fid: str, name: str, scope: str, owner: str
    ) -> dict[str, Any]:
        file_id(fid)
        filename(name)
        upload.close()
        digest = upload.digest.hexdigest()
        old = self.db.execute(
            "SELECT name,size,sha256,scope,owner FROM attachments WHERE id=?", (fid,)
        ).fetchone()
        if old:
            if tuple(old) != (name, upload.size, digest, scope, owner):
                raise ValueError(
                    "upload ID was already used for different content or ownership"
                )
            upload.path.unlink()  # redundant retry bytes, never the retained upload
            return self.get(fid, scope, owner)
        destination = self.objects / fid
        try:
            os.link(upload.path, destination, follow_symlinks=False)
        except FileExistsError:
            # Recovery after durable bytes but before catalog commit.
            with open_regular(destination) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(
                        "upload ID already has different stored bytes"
                    ) from None
        sync_dir(self.objects)
        with self.db:
            self.db.execute(
                "INSERT INTO attachments(id,name,size,sha256,scope,owner,created) VALUES (?,?,?,?,?,?,?)",
                (fid, name, upload.size, digest, scope, owner, time.time()),
            )
        upload.path.unlink()  # promotion completed; original remains in objects
        return self.get(fid, scope, owner)

    def get(self, fid: str, scope: str, owner: str | None = None) -> dict[str, Any]:
        file_id(fid)
        row = self.db.execute(
            "SELECT id,name,size,sha256,scope,owner,published FROM attachments WHERE id=?",
            (fid,),
        ).fetchone()
        if row is None or row[4] != scope or (not row[6] and row[5] != owner):
            raise KeyError("attachment not found")
        return dict(zip(("id", "name", "size", "sha256"), row[:4]))

    def publish(self, ids: list[str]) -> None:
        # No commit: the message owner includes this in its acceptance transaction.
        self.db.executemany(
            "UPDATE attachments SET published=1 WHERE id=?", [(fid,) for fid in ids]
        )

    def view(self, scope: str) -> Path:
        # Scope is service-assigned; hash it to keep paths independent of routing.
        return private_dir(self.views / hashlib.sha256(scope.encode()).hexdigest())

    def materialize(self, ids: list[str], scope: str) -> list[dict[str, Any]]:
        result = []
        for fid in ids:
            meta = self.get(fid, scope)
            suffix = Path(meta["name"]).suffix.lower()
            suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""
            target = self.view(scope) / (fid + suffix)
            if not target.exists():
                fd, temp = tempfile.mkstemp(dir=self.view(scope), prefix="copy-")
                with (
                    os.fdopen(fd, "wb") as out,
                    open_regular(self.objects / fid) as source,
                ):
                    shutil.copyfileobj(source, out, CHUNK)
                    out.flush()
                    os.fsync(out.fileno())
                os.chmod(temp, 0o400)
                os.replace(temp, target)
                sync_dir(target.parent)
            with open_regular(target) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != meta["sha256"]:
                    raise ValueError("agent attachment copy was changed")
            result.append(meta | {"path": str(target)})
        return result


def image_type(path: Path) -> str | None:
    """Only validated, bounded raster images are promoted to native image input.

    The stdlib-only bus can transfer every file without this optional decoder.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with (
            open_regular(path) as stream,
            Image.open(stream, formats=["PNG", "JPEG", "WEBP"]) as image,
        ):
            if (
                image.width * image.height > 16_000_000
                or max(image.width, image.height) > 8000
                or getattr(image, "n_frames", 1) != 1
            ):
                return None
            mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}.get(
                image.format or ""
            )
            image.load()
            return mime
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
