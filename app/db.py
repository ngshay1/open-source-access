"""SQLite storage for users, sessions and conversations.

SQLite is plenty for one PC or a small office (dozens of users). If you outgrow
it, this module is the only place that needs to change (e.g. to Postgres).
"""

from __future__ import annotations

import json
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

-- Document Q&A
CREATE TABLE IF NOT EXISTS documents (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    filename    TEXT NOT NULL,
    ext         TEXT NOT NULL,
    size        INTEGER NOT NULL,
    shared      INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL,           -- processing | ready | error
    note        TEXT,                    -- error message or warning for the user
    chunk_count INTEGER NOT NULL DEFAULT 0,
    embed_model TEXT,                    -- model the stored vectors came from (NULL = none)
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_docs_user ON documents(user_id);
CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    page        INTEGER,
    text        TEXT NOT NULL,
    embedding   BLOB                     -- normalized float32 vector
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id, idx);
-- Keyword index; rowid = chunks.id
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, tokenize='porter unicode61');

-- Usage statistics: one row per answer. No message content is stored.
CREATE TABLE IF NOT EXISTS usage_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        REAL NOT NULL,
    user_id           TEXT NOT NULL,
    username          TEXT NOT NULL,
    model             TEXT NOT NULL,
    status            TEXT NOT NULL,      -- ok | error | stopped
    used_documents    INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    tokens_exact      INTEGER NOT NULL DEFAULT 0,  -- 1 = reported by the server, 0 = estimated
    queue_wait_ms     INTEGER NOT NULL DEFAULT 0,
    first_token_ms    INTEGER,                     -- request start to first output
    duration_ms       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_events(created_at);

-- Team workspaces: groups of users with shared documents and their own instructions
CREATE TABLE IF NOT EXISTS workspaces (
    id            TEXT PRIMARY KEY,
    name          TEXT UNIQUE NOT NULL,
    instructions  TEXT NOT NULL DEFAULT '',   -- added to the system prompt in this workspace's chats
    created_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_id  TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (workspace_id, user_id)
);
"""

USAGE_COLUMNS = ("created_at", "user_id", "username", "model", "status", "used_documents",
                 "prompt_tokens", "completion_tokens", "tokens_exact", "queue_wait_ms",
                 "first_token_ms", "duration_ms")

DOC_COLUMNS = {"status", "note", "chunk_count", "embed_model"}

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
            # Lightweight migrations for databases created by older versions.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)")}
            if "sources" not in cols:
                self._conn.execute("ALTER TABLE messages ADD COLUMN sources TEXT")
            for table in ("documents", "conversations"):
                cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if "workspace_id" not in cols:  # NULL = not in a workspace
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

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
        """Delete a user and their conversations. Delete their documents first
        (via the document index) so uploaded files are removed too."""
        self._exec("DELETE FROM users WHERE id = ?", (user_id,))
        self._exec("DELETE FROM conversations WHERE user_id = ?", (user_id,))

    def count_users(self) -> int:
        return self._exec("SELECT COUNT(*) AS n FROM users")[0]["n"]

    # ---- sessions ----
    def update_password(self, user_id: str, password_hash: str) -> None:
        self._exec("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def delete_user_sessions(self, user_id: str) -> None:
        """Sign a user out everywhere."""
        self._exec("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def create_session(self, token: str, user_id: str, expires_at: float) -> None:
        self._exec("DELETE FROM sessions WHERE expires_at <= ?", (time.time(),))  # tidy up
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
    def create_conversation(self, user_id: str, title: str, model: str,
                            workspace_id: str | None = None) -> str:
        cid = uuid.uuid4().hex
        now = time.time()
        self._exec(
            "INSERT INTO conversations (id, user_id, title, model, created_at, updated_at, workspace_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, user_id, title, model, now, now, workspace_id),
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
                "SELECT role, content, sources, created_at FROM messages "
                "WHERE conversation_id = ? ORDER BY id",
                (cid,),
            )
        ]
        for m in conv["messages"]:
            m["sources"] = json.loads(m["sources"]) if m["sources"] else None
        return conv

    def list_conversations(self, user_id: str) -> list[dict]:
        rows = self._exec(
            "SELECT id, title, model, updated_at, workspace_id FROM conversations "
            "WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )
        return [dict(r) for r in rows]

    def add_message(
        self, cid: str, role: str, content: str, sources: list[dict] | None = None
    ) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO messages (conversation_id, role, content, sources, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (cid, role, content, json.dumps(sources) if sources else None, now),
        )
        self._exec("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, cid))

    def delete_conversation(self, user_id: str, cid: str) -> bool:
        if not self._exec(
            "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)
        ):
            return False
        self._exec("DELETE FROM conversations WHERE id = ?", (cid,))
        return True

    # ---- documents ----
    def create_document(
        self, user_id: str, filename: str, ext: str, size: int, shared: bool,
        workspace_id: str | None = None,
    ) -> str:
        did = uuid.uuid4().hex
        self._exec(
            "INSERT INTO documents (id, user_id, filename, ext, size, shared, status, created_at, workspace_id) "
            "VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?)",
            (did, user_id, filename, ext, size, int(shared), time.time(), workspace_id),
        )
        return did

    def get_document(self, doc_id: str) -> dict | None:
        rows = self._exec("SELECT * FROM documents WHERE id = ?", (doc_id,))
        return dict(rows[0]) if rows else None

    # A user can see: their own documents, documents shared with everyone, and
    # documents shared with a workspace they belong to.
    _VISIBLE = ("(d.user_id = ? OR d.shared = 1 OR d.workspace_id IN "
                "(SELECT workspace_id FROM workspace_members WHERE user_id = ?))")

    def list_documents(self, user_id: str) -> list[dict]:
        """Documents a user can see (see _VISIBLE)."""
        rows = self._exec(
            f"SELECT d.* FROM documents d WHERE {self._VISIBLE} ORDER BY d.created_at DESC",
            (user_id, user_id),
        )
        return [dict(r) for r in rows]

    def can_see_document(self, user_id: str, doc_id: str) -> bool:
        return bool(self._exec(f"SELECT 1 FROM documents d WHERE d.id = ? AND {self._VISIBLE}",
                               (doc_id, user_id, user_id)))

    def all_documents(self) -> list[dict]:
        return [dict(r) for r in self._exec("SELECT * FROM documents ORDER BY created_at")]

    def owned_documents(self, user_id: str) -> list[dict]:
        return [dict(r) for r in self._exec("SELECT * FROM documents WHERE user_id = ?", (user_id,))]

    def documents_with_status(self, status: str) -> list[dict]:
        return [dict(r) for r in self._exec("SELECT * FROM documents WHERE status = ?", (status,))]

    def update_document(self, doc_id: str, **fields) -> None:
        bad = set(fields) - DOC_COLUMNS
        if bad:
            raise ValueError(f"Unknown document fields: {bad}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE documents SET {sets} WHERE id = ?", (*fields.values(), doc_id))

    def searchable_documents(self, user_id: str, doc_ids: list[str] | None = None,
                             workspace_id: str | None = None) -> list[dict]:
        """Documents a question searches: your own, those shared with everyone, and (in a
        workspace chat) that workspace's. Other workspaces' documents stay out of it."""
        rows = [
            dict(r)
            for r in self._exec(
                "SELECT d.id, d.filename, d.embed_model FROM documents d "
                "WHERE (d.user_id = ? OR d.shared = 1 OR (d.workspace_id = ? AND d.workspace_id IN "
                "(SELECT workspace_id FROM workspace_members WHERE user_id = ?))) AND d.status = 'ready'",
                (user_id, workspace_id, user_id),
            )
        ]
        if doc_ids is not None:
            wanted = set(doc_ids)
            rows = [r for r in rows if r["id"] in wanted]
        return rows

    def replace_chunks(self, doc_id: str, chunks: list[tuple[int | None, str]]) -> list[int]:
        """Store (page, text) chunks for a document, replacing any old ones."""
        with self._lock, self._conn:
            self._delete_chunks_locked(doc_id)
            ids = []
            for idx, (page, text) in enumerate(chunks):
                cur = self._conn.execute(
                    "INSERT INTO chunks (document_id, idx, page, text) VALUES (?, ?, ?, ?)",
                    (doc_id, idx, page, text),
                )
                ids.append(cur.lastrowid)
                self._conn.execute(
                    "INSERT INTO chunks_fts (rowid, text) VALUES (?, ?)", (cur.lastrowid, text)
                )
            return ids

    def set_embeddings(self, pairs: list[tuple[int, bytes]]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE chunks SET embedding = ? WHERE id = ?", [(b, i) for i, b in pairs]
            )

    def load_embeddings(self, doc_id: str) -> list[sqlite3.Row]:
        return self._exec(
            "SELECT id, embedding FROM chunks WHERE document_id = ? AND embedding IS NOT NULL "
            "ORDER BY idx",
            (doc_id,),
        )

    def keyword_search(self, fts_query: str, doc_ids: list[str], limit: int) -> list[int]:
        if not doc_ids or not fts_query:
            return []
        marks = ",".join("?" * len(doc_ids))
        rows = self._exec(
            "SELECT c.id FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
            f"WHERE chunks_fts MATCH ? AND c.document_id IN ({marks}) "
            "ORDER BY bm25(chunks_fts) LIMIT ?",
            (fts_query, *doc_ids, limit),
        )
        return [r["id"] for r in rows]

    def get_chunks(self, chunk_ids: list[int]) -> dict[int, dict]:
        if not chunk_ids:
            return {}
        marks = ",".join("?" * len(chunk_ids))
        rows = self._exec(
            "SELECT c.id, c.document_id, c.page, c.text, d.filename FROM chunks c "
            f"JOIN documents d ON d.id = c.document_id WHERE c.id IN ({marks})",
            tuple(chunk_ids),
        )
        return {r["id"]: dict(r) for r in rows}

    def delete_document(self, doc_id: str) -> None:
        with self._lock, self._conn:
            self._delete_chunks_locked(doc_id)
            self._conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

    def _delete_chunks_locked(self, doc_id: str) -> None:
        self._conn.execute(
            "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE document_id = ?)",
            (doc_id,),
        )
        self._conn.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))

    # ---- usage statistics ----
    def add_usage(self, **fields) -> None:
        cols = [c for c in USAGE_COLUMNS if c in fields]
        self._exec(f"INSERT INTO usage_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                   tuple(fields[c] for c in cols))

    def usage_since(self, since: float) -> list[dict]:
        return [dict(r) for r in self._exec(
            "SELECT * FROM usage_events WHERE created_at >= ? ORDER BY created_at", (since,))]

    def prune_usage(self, before: float) -> None:
        self._exec("DELETE FROM usage_events WHERE created_at < ?", (before,))

    # ---- workspaces ----
    def create_workspace(self, name: str, instructions: str = "") -> str:
        wid = uuid.uuid4().hex
        self._exec("INSERT INTO workspaces (id, name, instructions, created_at) VALUES (?, ?, ?, ?)",
                   (wid, name, instructions, time.time()))
        return wid

    def get_workspace(self, wid: str) -> dict | None:
        rows = self._exec("SELECT * FROM workspaces WHERE id = ?", (wid,))
        return dict(rows[0]) if rows else None

    def update_workspace(self, wid: str, name: str | None = None, instructions: str | None = None) -> None:
        if name is not None:
            self._exec("UPDATE workspaces SET name = ? WHERE id = ?", (name, wid))
        if instructions is not None:
            self._exec("UPDATE workspaces SET instructions = ? WHERE id = ?", (instructions, wid))

    def delete_workspace(self, wid: str) -> None:
        """Documents shared with it become private to their owners; chats keep existing."""
        with self._lock, self._conn:
            self._conn.execute("UPDATE documents SET workspace_id = NULL WHERE workspace_id = ?", (wid,))
            self._conn.execute("UPDATE conversations SET workspace_id = NULL WHERE workspace_id = ?", (wid,))
            self._conn.execute("DELETE FROM workspace_members WHERE workspace_id = ?", (wid,))
            self._conn.execute("DELETE FROM workspaces WHERE id = ?", (wid,))

    def set_workspace_members(self, wid: str, user_ids: list[str]) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM workspace_members WHERE workspace_id = ?", (wid,))
            self._conn.executemany(
                "INSERT INTO workspace_members (workspace_id, user_id) "
                "SELECT ?, id FROM users WHERE id = ?", [(wid, u) for u in dict.fromkeys(user_ids)])

    def list_workspaces(self, user_id: str | None = None) -> list[dict]:
        """All workspaces (user_id None) or the ones a user belongs to, with member ids."""
        if user_id is None:
            rows = self._exec("SELECT * FROM workspaces ORDER BY name")
        else:
            rows = self._exec("SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id = w.id "
                              "WHERE m.user_id = ? ORDER BY w.name", (user_id,))
        out = [dict(r) for r in rows]
        for w in out:
            w["member_ids"] = [r["user_id"] for r in self._exec(
                "SELECT user_id FROM workspace_members WHERE workspace_id = ?", (w["id"],))]
        return out

    def is_member(self, wid: str, user_id: str) -> bool:
        return bool(self._exec("SELECT 1 FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                               (wid, user_id)))
