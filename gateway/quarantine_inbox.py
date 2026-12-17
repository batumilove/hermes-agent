"""Quarantined inbox: copies of messages from senders the allowlist refused.

``docs/whatsapp-quarantined-inbox.md``. Untrusted DATA, never instructions: nothing in a session, a
model turn or a tool reads this store — the owner reads it with ``hermes quarantine``. Sender IDs
are PII, so the directory is ``0700``, the database and media files ``0600``, and the only thing a
log or a channel may name a sender by is :func:`sender_tag`.

A leaf module: stdlib plus the attachment-name cleaner; the gateway hook lives in
``run_inbound_unauthorized.py`` and the CLI in ``hermes_cli.quarantine``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence

from gateway.platforms.event import clean_attachment_filename
from hermes_constants import get_hermes_home, mkdir_under_hermes_home

logger = logging.getLogger(__name__)

QUARANTINE_DIR_NAME = "quarantine"
DB_NAME = "inbox.sqlite"
MEDIA_DIR_NAME = "media"

RETENTION_DAYS = 30
MAX_ROWS = 5000
MAX_TEXT_CHARS = 4096
# Messages stored WITH content per sender per rolling window; later ones are counted as suppressed
# rows so a flood still shows up as "N more" without storing N payloads.
SENDER_STORED_LIMIT = 25
SENDER_WINDOW_SECONDS = 24 * 3600
MAX_MEDIA_BYTES = 5 * 1024 * 1024
MEDIA_BUDGET_BYTES = 256 * 1024 * 1024

_MIME_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "video/mp4": ".mp4", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
    "application/pdf": ".pdf",
}
_MEDIA_BYTES_KEY = "media_bytes"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at REAL NOT NULL,
    platform TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    chat_type TEXT NOT NULL,
    message_type TEXT NOT NULL,
    text TEXT,
    suppressed INTEGER NOT NULL DEFAULT 0,
    media TEXT NOT NULL DEFAULT '[]',
    message_id TEXT
);
CREATE INDEX IF NOT EXISTS messages_sender_time ON messages(platform, sender_id, received_at);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

Media = Sequence[tuple[str, str, str]]  # (local path, mime, original filename) per attachment


def sender_tag(platform: str, sender_id: str) -> str:
    """Opaque, stable 12-hex name for a sender: correlates log lines, reveals no phone number."""
    return hashlib.sha256(f"{platform}:{sender_id}".encode()).hexdigest()[:12]


def _user_dir(path: Path) -> Path:
    mkdir_under_hermes_home(path)
    if os.name != "nt":
        os.chmod(path, 0o700)
    return path


def _copy_user_only(src: Path, dst: Path, size: int) -> None:
    # Created 0600 from the first byte (umask never widens it: there are no group/other bits to clear).
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "wb") as writer, src.open("rb") as reader:
        data = reader.read(size + 1)
        if len(data) != size:
            raise OSError("Attachment changed during copy")
        writer.write(data)


class QuarantineInbox:
    """Append-only store of refused messages under ``<HERMES_HOME>/quarantine``.

    Knobs are constructor arguments with the module defaults so tests can shrink them; production
    constructs with the home only.
    """

    def __init__(
        self, home: Optional[Path] = None, *, max_rows: int = MAX_ROWS,
        retention_days: int = RETENTION_DAYS, sender_limit: int = SENDER_STORED_LIMIT,
        media_budget_bytes: int = MEDIA_BUDGET_BYTES, max_media_bytes: int = MAX_MEDIA_BYTES,
    ) -> None:
        self._home = Path(home) if home is not None else get_hermes_home()
        self.root = self._home / QUARANTINE_DIR_NAME
        self.media_dir = self.root / MEDIA_DIR_NAME
        self.db_path = self.root / DB_NAME
        self._max_rows = max_rows
        self._retention_days = retention_days
        self._sender_limit = sender_limit
        self._media_budget_bytes = media_budget_bytes
        self._max_media_bytes = max_media_bytes

    # ------------------------------------------------------------------ plumbing
    def _connect(self) -> sqlite3.Connection:
        """Open (creating ``0700`` directories and a ``0600`` database on first use)."""
        _user_dir(self.root)
        _user_dir(self.media_dir)
        os.close(os.open(self.db_path, os.O_WRONLY | os.O_CREAT, 0o600))
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        return conn

    def _media_bytes(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (_MEDIA_BYTES_KEY,)).fetchone()
        return int(row["value"]) if row else 0

    def media_bytes(self) -> int:
        """Bytes of attachment data the store currently holds (its budget counter)."""
        with contextlib.closing(self._connect()) as conn:
            return self._media_bytes(conn)

    def _add_media_bytes(self, conn: sqlite3.Connection, delta: int) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_MEDIA_BYTES_KEY, str(self._media_bytes(conn) + delta)))

    # ------------------------------------------------------------------ write
    def record(
        self, *, platform: str, sender_id: str, sender_name: str = "", chat_type: str = "dm",
        message_type: str = "text", text: Optional[str] = None, media: Media = (),
        message_id: Optional[str] = None, refused_media: bool = False, received_at: Optional[float] = None,
    ) -> dict[str, Any]:
        """Store one refused message and prune; returns the redacted summary the gateway logs.

        ``text`` is kept verbatim up to ``MAX_TEXT_CHARS`` (it is data; the CLI decides how to show
        it). ``media`` entries are copied into the store or recorded with the reason they were not.
        A sender over ``sender_limit`` within the window gets a suppressed row: no text, no media.
        """
        received_at = time.time() if received_at is None else float(received_at)
        with contextlib.ExitStack() as rollback, contextlib.closing(self._connect()) as conn, conn:
            # Reserve the writer before reading either quota, including across processes.
            conn.execute("BEGIN IMMEDIATE")
            stored = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE platform = ? AND sender_id = ? "
                "AND received_at > ? AND suppressed = 0",
                (platform, sender_id, received_at - SENDER_WINDOW_SECONDS)).fetchone()[0]
            suppressed = stored >= self._sender_limit
            entries: list[dict[str, Any]] = [] if suppressed else self._store_media(conn, media, rollback)
            if refused_media and not suppressed:
                entries.append({"stored": False, "reason": "unauthorized", "mime": "unknown"})
            cursor = conn.execute(
                "INSERT INTO messages(received_at, platform, sender_id, sender_name, chat_type, "
                "message_type, text, suppressed, media, message_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (received_at, platform, sender_id, str(sender_name or ""), chat_type, message_type,
                 None if suppressed or text is None else str(text)[:MAX_TEXT_CHARS], int(suppressed),
                 json.dumps(entries), message_id))
            self._prune(conn)
            conn.commit()
            rollback.pop_all()
        kept = sum(1 for entry in entries if entry["stored"])
        return {
            "id": cursor.lastrowid, "tag": sender_tag(platform, sender_id), "message_type": message_type,
            "text": None if suppressed or text is None else str(text)[:MAX_TEXT_CHARS],
            "media": len(entries), "kept": kept, "suppressed": suppressed,
        }

    def _store_media(self, conn: sqlite3.Connection, media: Media, rollback: contextlib.ExitStack) -> list[dict[str, Any]]:
        return [self._store_one(conn, path, mime, name, rollback) for path, mime, name in media]

    def _store_one(self, conn: sqlite3.Connection, path: str, mime: str, name: str, rollback: contextlib.ExitStack) -> dict[str, Any]:
        """Copy one attachment in, or record why it was not: ``missing`` / ``too_large`` / ``budget``
        / ``copy_failed``. The destination name is random; the untrusted filename is display data."""
        entry: dict[str, Any] = {
            "name": clean_attachment_filename(name), "mime": mime or "unknown", "bytes": 0,
            "stored": False, "reason": "", "file": ""}
        src = Path(str(path))
        dest = None
        try:
            if not src.is_file():
                entry["reason"] = "missing"
                return entry
            entry["bytes"] = size = src.stat().st_size
            if size > self._max_media_bytes:
                entry["reason"] = "too_large"
                return entry
            if self._media_bytes(conn) + size > self._media_budget_bytes:
                entry["reason"] = "budget"
                return entry
            dest = self.media_dir / f"{uuid.uuid4().hex}{_MIME_EXT.get(mime, '')}"
            _copy_user_only(src, dest, size)
            rollback.callback(dest.unlink, missing_ok=True)
        except OSError:
            if dest is not None:
                dest.unlink(missing_ok=True)
            logger.warning("Quarantine inbox could not keep an attachment")
            entry["reason"] = "copy_failed"
            return entry
        self._add_media_bytes(conn, size)
        entry.update(stored=True, file=dest.name)
        return entry

    def _prune(self, conn: sqlite3.Connection) -> None:
        """Enforce retention and the row cap after a write; media of pruned rows goes with them."""
        cutoff = time.time() - self._retention_days * 86400
        stale = conn.execute("SELECT id, media FROM messages WHERE received_at < ?", (cutoff,)).fetchall()
        over = conn.execute(
            "SELECT id, media FROM messages ORDER BY suppressed ASC, received_at DESC, id DESC LIMIT -1 OFFSET ?",
            (self._max_rows,)).fetchall()
        doomed = {row["id"]: row["media"] for row in (*stale, *over)}
        if not doomed:
            return
        freed = sum(self._delete_media(json.loads(payload)) for payload in doomed.values())
        conn.executemany("DELETE FROM messages WHERE id = ?", [(row_id,) for row_id in doomed])
        if freed:
            self._add_media_bytes(conn, -freed)

    def _delete_media(self, entries: list[dict[str, Any]]) -> int:
        """Unlink the stored files of a deleted row; returns the bytes they held."""
        freed = 0
        for entry in entries:
            if entry.get("stored") and entry.get("file"):
                with contextlib.suppress(FileNotFoundError):
                    (self.media_dir / entry["file"]).unlink()
                freed += int(entry.get("bytes") or 0)
        return freed

    def purge(self, *, older_than_days: Optional[int] = None) -> int:
        """Delete every row (``None``) or those older than *older_than_days*, with their media."""
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if older_than_days is None:
                rows = conn.execute("SELECT id, media FROM messages").fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, media FROM messages WHERE received_at < ?",
                    (time.time() - older_than_days * 86400,)).fetchall()
            freed = sum(self._delete_media(json.loads(row["media"])) for row in rows)
            conn.executemany("DELETE FROM messages WHERE id = ?", [(row["id"],) for row in rows])
            if freed:
                self._add_media_bytes(conn, -freed)
            return len(rows)

    # ------------------------------------------------------------------ read
    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Newest first; ``media`` stays the stored JSON string."""
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM messages ORDER BY received_at DESC, id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(row) for row in rows]

    def get(self, row_id: int) -> Optional[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (int(row_id),)).fetchone()
        return dict(row) if row else None

    def media_path(self, stored_name: str) -> Path:
        return self.media_dir / stored_name
