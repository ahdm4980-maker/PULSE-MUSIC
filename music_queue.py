"""Persistent, per-chat music request queues for PULSE-MUSIC.

Only metadata and Telegram file IDs are stored. Temporary download paths and
short-lived extractor URLs are deliberately never persisted.
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

MAX_QUEUE_PER_CHAT = 50


class QueueFullError(ValueError):
    """Raised when a chat reaches its pending-track limit."""


class MusicQueueStore:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.getenv("MUSIC_QUEUE_DB", "music_queue.sqlite3")
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS music_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    payload TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_music_queue_chat_position
                ON music_queue(chat_id, position, id)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS music_queue_settings (
                    chat_id INTEGER PRIMARY KEY,
                    repeat_mode TEXT NOT NULL DEFAULT 'off'
                )
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA journal_mode=WAL")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _encode(track: dict[str, Any]) -> str:
        # Keep only safe, durable request metadata.
        allowed = {
            "kind", "query", "file_id", "title", "duration", "is_video",
            "media_type", "has_audio", "has_video", "message_id", "media_class",
            "mime_type", "file_size", "file_name", "_startup_retry", "_request_id",
            "requester", "requester_id",
        }
        clean = {key: track.get(key) for key in allowed if key in track}
        return json.dumps(clean, ensure_ascii=False)

    def add(self, chat_id: int, track: dict[str, Any], *, front: bool = False) -> int:
        with self._connect() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM music_queue WHERE chat_id=?", (chat_id,)
            ).fetchone()[0]
            if count >= MAX_QUEUE_PER_CHAT:
                raise QueueFullError(f"حداکثر {MAX_QUEUE_PER_CHAT} آهنگ در صف مجاز است.")
            row = db.execute(
                "SELECT MIN(position), MAX(position) FROM music_queue WHERE chat_id=?",
                (chat_id,),
            ).fetchone()
            if front:
                position = (row[0] - 1) if row[0] is not None else 0
            else:
                position = (row[1] + 1) if row[1] is not None else 0
            db.execute(
                "INSERT INTO music_queue(chat_id, position, payload) VALUES(?,?,?)",
                (chat_id, position, self._encode(track)),
            )
            return count + 1

    def discard_startup_retries(self, chat_id: int) -> int:
        """Remove requests previously requeued only because stream startup failed."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id, payload FROM music_queue WHERE chat_id=? ORDER BY position, id",
                (chat_id,),
            ).fetchall()
            retry_ids = [
                row_id for row_id, payload in rows
                if json.loads(payload).get("_startup_retry")
            ]
            if retry_ids:
                db.executemany("DELETE FROM music_queue WHERE id=?", [(row_id,) for row_id in retry_ids])
            return len(retry_ids)

    def discard_legacy_head_telegram(self, chat_id: int) -> bool:
        """Drop one pre-diagnostics Telegram head item that cannot be correlated to a message.

        Older releases persisted failed Telegram retries without a retry marker or
        source message ID. When a user submits a new direct Telegram file while idle,
        that unidentifiable head item is the known stale-retry compatibility case.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id, payload FROM music_queue WHERE chat_id=? ORDER BY position, id LIMIT 1",
                (chat_id,),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row[1])
            if payload.get("kind") != "telegram" or payload.get("message_id"):
                return False
            db.execute("DELETE FROM music_queue WHERE id=?", (row[0],))
            return True

    def pop_next(self, chat_id: int) -> dict[str, Any] | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id, payload FROM music_queue WHERE chat_id=? "
                "ORDER BY position, id LIMIT 1", (chat_id,)
            ).fetchone()
            if row is None:
                db.commit()
                return None
            db.execute("DELETE FROM music_queue WHERE id=?", (row[0],))
            db.commit()
            return json.loads(row[1])

    def peek(self, chat_id: int) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM music_queue WHERE chat_id=? "
                "ORDER BY position, id LIMIT 1", (chat_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def list(self, chat_id: int) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM music_queue WHERE chat_id=? "
                "ORDER BY position, id", (chat_id,)
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def count(self, chat_id: int) -> int:
        with self._connect() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM music_queue WHERE chat_id=?", (chat_id,)
            ).fetchone()[0])

    def clear(self, chat_id: int) -> int:
        with self._connect() as db:
            cursor = db.execute("DELETE FROM music_queue WHERE chat_id=?", (chat_id,))
            return int(cursor.rowcount)

    def shuffle(self, chat_id: int) -> int:
        tracks = self.list(chat_id)
        random.shuffle(tracks)
        with self._connect() as db:
            db.execute("DELETE FROM music_queue WHERE chat_id=?", (chat_id,))
            db.executemany(
                "INSERT INTO music_queue(chat_id, position, payload) VALUES(?,?,?)",
                [(chat_id, i, self._encode(track)) for i, track in enumerate(tracks)],
            )
        return len(tracks)

    def set_repeat_mode(self, chat_id: int, mode: str) -> None:
        if mode not in {"off", "track", "queue"}:
            raise ValueError("حالت تکرار نامعتبر است.")
        with self._connect() as db:
            db.execute(
                "INSERT INTO music_queue_settings(chat_id, repeat_mode) VALUES(?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET repeat_mode=excluded.repeat_mode",
                (chat_id, mode),
            )

    def get_repeat_mode(self, chat_id: int) -> str:
        with self._connect() as db:
            row = db.execute(
                "SELECT repeat_mode FROM music_queue_settings WHERE chat_id=?",
                (chat_id,),
            ).fetchone()
        return row[0] if row else "off"
