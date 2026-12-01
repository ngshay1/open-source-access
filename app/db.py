"""SQLite storage for users, sessions and conversations.

SQLite is plenty for one PC or a small office (dozens of users). If you outgrow
it, this module is the only place that needs to change (e.g. to Postgres).
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    title      TEXT NOT NULL,
    model      TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    created_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, id);
"""

# The user id used when AUTH_MODE=none (single-user personal mode).
LOCAL_USER_ID = "local"


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)

    def _exec(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
            self._conn.commit()
            return rows

    # ---- users ----
    def create_user(self, username: str, password_hash: str, is_admin: bool) -> str:
        uid = uuid.uuid4().hex
        self._exec(
            "INSERT INTO users (id, username, password_hash, is_admin, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (uid, username, password_hash, int(is_admin), time.time()),
        )
        return uid

    def get_user_by_name(self, username: str) -> sqlite3.Row | None:
        rows = self._exec("SELECT * FROM users WHERE username = ?", (username,))
        return rows[0] if rows else None

    def get_user(self, user_id: str) -> sqlite3.Row | None:
        rows = self._exec("SELECT * FROM users WHERE id = ?", (user_id,))
        return rows[0] if rows else None

    def list_users(self) -> list[dict]:
        rows = self._exec(
            "SELECT id, username, is_admin, created_at FROM users ORDER BY username"
        )
        return [dict(r) for r in rows]

    def delete_user(self, user_id: str) -> None:
        self._exec("DELETE FROM users WHERE id = ?", (user_id,))
        self._exec("DELETE FROM conversations WHERE user_id = ?", (user_id,))

    def count_users(self) -> int:
        return self._exec("SELECT COUNT(*) AS n FROM users")[0]["n"]

    # ---- sessions ----
    def create_session(self, token: str, user_id: str, expires_at: float) -> None:
        self._exec(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user_id, expires_at),
        )

    def get_session_user(self, token: str) -> sqlite3.Row | None:
        rows = self._exec(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? AND s.expires_at > ?",
            (token, time.time()),
        )
        return rows[0] if rows else None

    def delete_session(self, token: str) -> None:
        self._exec("DELETE FROM sessions WHERE token = ?", (token,))

    # ---- conversations ----
    def create_conversation(self, user_id: str, title: str, model: str) -> str:
        cid = uuid.uuid4().hex
        now = time.time()
        self._exec(
            "INSERT INTO conversations (id, user_id, title, model, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (cid, user_id, title, model, now, now),
        )
        return cid

    def get_conversation(self, user_id: str, cid: str) -> dict | None:
        rows = self._exec(
            "SELECT * FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)
        )
        if not rows:
            return None
        conv = dict(rows[0])
        conv["messages"] = [
            dict(m)
            for m in self._exec(
                "SELECT role, content, created_at FROM messages "
                "WHERE conversation_id = ? ORDER BY id",
                (cid,),
            )
        ]
        return conv

    def list_conversations(self, user_id: str) -> list[dict]:
        rows = self._exec(
            "SELECT id, title, model, updated_at FROM conversations "
            "WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )
        return [dict(r) for r in rows]

    def add_message(self, cid: str, role: str, content: str) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO messages (conversation_id, role, content, created_at) "
            "VALUES (?, ?, ?, ?)",
            (cid, role, content, now),
        )
        self._exec("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, cid))

    def delete_conversation(self, user_id: str, cid: str) -> bool:
        if not self._exec(
            "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)
        ):
            return False
        self._exec("DELETE FROM conversations WHERE id = ?", (cid,))
        return True
