"""Optional stdio MCP tools for a managed agent's own bus identity."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import urllib.request
from pathlib import Path
from typing import Any

from .files import CHUNK, MAX_FILE_BYTES, file_id, open_regular


def main() -> None:
    from mcp.server.mcpserver import MCPServer

    socket_path = os.environ.get("ARKE_MANAGED_SOCKET")
    url, key = (
        os.environ.get("ARKE_MANAGED_URL", ""),
        os.environ.get("ARKE_MANAGED_KEY", ""),
    )
    server = MCPServer("arke")

    def call(tool: str, data: dict[str, Any]) -> Any:
        if socket_path:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(30)
                connection.connect(
                    "\0" + socket_path[1:]
                    if socket_path.startswith("@")
                    else socket_path
                )
                connection.sendall(
                    (json.dumps({"tool": tool, "data": data}) + "\n").encode()
                )
                with connection.makefile("rb") as stream:
                    reply = json.loads(stream.readline(8 * 1024 * 1024))
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]
        request = urllib.request.Request(
            url + "/" + tool,
            data=json.dumps(data).encode(),
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    @server.tool()
    def arke_list() -> Any:
        """List other agents on this bus."""
        return call("list", {})

    @server.tool()
    def arke_send(
        to: list[str], text: str, request_id: str, attachments: list[str] | None = None
    ) -> Any:
        """Send a message. Choose a unique request_id and reuse it if retrying this exact send."""
        return call(
            "send",
            {
                "to": to,
                "text": text,
                "request_id": request_id,
                "attachments": attachments or [],
            },
        )

    @server.tool()
    def arke_upload(path: str, upload_id: str) -> Any:
        """Upload a local file (at most 10 MB). Choose 32 lowercase hex characters for upload_id, reuse on retry, then attach the returned ID using arke_send. Upload alone does not share it."""
        file_id(upload_id)
        source = Path(path)
        with open_regular(source) as stream:
            if os.fstat(stream.fileno()).st_size > MAX_FILE_BYTES:
                raise ValueError("file exceeds 10 MB")
            try:
                call("file_begin", {"id": upload_id, "name": source.name})
                offset = 0
                while chunk := stream.read(CHUNK):
                    call(
                        "file_write",
                        {
                            "id": upload_id,
                            "offset": offset,
                            "data": base64.b64encode(chunk).decode(),
                        },
                    )
                    offset += len(chunk)
                return call("file_finish", {"id": upload_id})
            finally:
                # Idempotent even if begin/finish succeeded but its reply was lost.
                # Failed cleanup is covered by the host's transfer deadline.
                with contextlib.suppress(Exception):
                    call("file_abort", {"id": upload_id})

    @server.tool()
    def arke_download(file_id: str, destination: str) -> Any:
        """Download a message attachment to a new local file; never overwrites a file. Partial downloads remain on failure."""
        offset = 0
        digest = hashlib.sha256()
        with Path(destination).open("xb") as target:
            while True:
                reply = call("file_read", {"id": file_id, "offset": offset})
                chunk = base64.b64decode(reply["data"], validate=True)
                if offset + len(chunk) > MAX_FILE_BYTES:
                    raise ValueError("download exceeds 10 MB")
                target.write(chunk)
                digest.update(chunk)
                offset += len(chunk)
                if offset == reply["size"]:
                    if digest.hexdigest() != reply["sha256"]:
                        raise ValueError("attachment checksum mismatch")
                    return {"path": destination, "size": offset}
                if not chunk:
                    raise ValueError("incomplete download")

    @server.tool()
    def arke_inbox() -> Any:
        """Read one batch of external messages. Acknowledge exactly its delivery IDs after consuming it. If more is true, read the next batch within this turn. Report oversized IDs to the owner; do not repeatedly poll them."""
        return call("inbox", {})

    @server.tool()
    def arke_ack(ids: list[int]) -> Any:
        """Acknowledge exactly the delivery IDs returned by arke_inbox after reading them."""
        return call("ack", {"ids": ids})

    server.run()


if __name__ == "__main__":
    main()
