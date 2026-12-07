from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pmail.domain import ActionKind, RawMessage, ThreadStatus, TriageBucket

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY,
    file_relpath TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,
    from_email TEXT NOT NULL,
    from_name TEXT NOT NULL,
    last_message_id TEXT NOT NULL,
    last_date TEXT NOT NULL,
    status TEXT NOT NULL,
    bucket TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    triaged_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    source_ref TEXT NOT NULL UNIQUE,
    sent_at TEXT NOT NULL,
    from_email TEXT NOT NULL,
    from_name TEXT NOT NULL,
    to_addrs TEXT NOT NULL,
    cc_addrs TEXT NOT NULL,
    snippet TEXT NOT NULL,
    body_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applied_actions (
    action_key TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    external_ref TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_threads_status ON threads(status);
CREATE INDEX IF NOT EXISTS idx_messages_thread_id ON messages(thread_id);
CREATE INDEX IF NOT EXISTS idx_applied_actions_thread_id ON applied_actions(thread_id);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_db_path(path: Path | str) -> Path | str:
    if str(path) == ":memory:":
        return ":memory:"
    p = Path(path)
    if p.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
        return p
    return p / ".local" / "state.sqlite"


class StateStore:
    def __init__(self, path: Path | str) -> None:
        resolved = _resolve_db_path(path)
        self.db_path = resolved
        if isinstance(resolved, Path):
            resolved.parent.mkdir(parents=True, exist_ok=True)
            conn_target = str(resolved)
        else:
            conn_target = resolved

        self.conn = sqlite3.connect(conn_target)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        with self.conn:
            self.conn.executescript(_SCHEMA_SQL)

    @classmethod
    def for_vault(cls, vault_path: Path | str) -> StateStore:
        return cls(Path(vault_path) / ".local" / "state.sqlite")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def get_sync_value(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM sync_state WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_sync_value(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def upsert_thread(
        self,
        *,
        thread_id: str,
        file_relpath: str,
        subject: str,
        from_email: str,
        from_name: str = "",
        last_message_id: str = "",
        last_date: str = "",
        status: ThreadStatus = "new",
        bucket: TriageBucket = "",
        project: str = "",
        triaged_at: str = "",
        updated_at: str = "",
    ) -> None:
        ts = updated_at or _utc_now()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO threads (
                    thread_id, file_relpath, subject, from_email, from_name,
                    last_message_id, last_date, status, bucket, project,
                    triaged_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    file_relpath = excluded.file_relpath,
                    subject = excluded.subject,
                    from_email = excluded.from_email,
                    from_name = excluded.from_name,
                    last_message_id = excluded.last_message_id,
                    last_date = excluded.last_date,
                    status = excluded.status,
                    bucket = excluded.bucket,
                    project = excluded.project,
                    triaged_at = excluded.triaged_at,
                    updated_at = excluded.updated_at
                """,
                (
                    thread_id,
                    file_relpath,
                    subject,
                    from_email,
                    from_name,
                    last_message_id,
                    last_date,
                    status,
                    bucket,
                    project,
                    triaged_at,
                    ts,
                ),
            )

    def get_thread(self, thread_id: str) -> dict[str, str] | None:
        row = self.conn.execute(
            "SELECT * FROM threads WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        return {k: str(row[k]) for k in row.keys()} if row is not None else None

    def list_threads(self, status: ThreadStatus | None = None) -> list[dict[str, str]]:
        if status is None:
            rows = self.conn.execute(
                "SELECT * FROM threads ORDER BY last_date DESC, thread_id ASC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM threads WHERE status = ? ORDER BY last_date DESC, thread_id ASC",
                (status,),
            ).fetchall()
        return [{k: str(r[k]) for k in r.keys()} for r in rows]

    def record_message(self, msg: RawMessage) -> bool:
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    message_id, thread_id, source_ref, sent_at, from_email,
                    from_name, to_addrs, cc_addrs, snippet, body_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.message_id,
                    msg.thread_id,
                    msg.source_ref,
                    msg.sent_at,
                    msg.from_email,
                    msg.from_name,
                    json.dumps(list(msg.to_addrs), ensure_ascii=False),
                    json.dumps(list(msg.cc_addrs), ensure_ascii=False),
                    msg.snippet,
                    msg.body_hash(),
                ),
            )
            return cur.rowcount > 0

    def has_applied_action(self, action_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM applied_actions WHERE action_key = ?",
            (action_key,),
        ).fetchone()
        return row is not None

    def record_applied_action(
        self,
        *,
        action_key: str,
        thread_id: str,
        kind: ActionKind | str,
        target: str,
        payload: Mapping[str, Any] | str = "",
        external_ref: str = "",
        applied_at: str = "",
    ) -> bool:
        if isinstance(payload, str):
            payload_json = payload if payload else "{}"
        else:
            payload_json = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        ts = applied_at or _utc_now()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO applied_actions (
                    action_key, thread_id, kind, target, payload_json,
                    external_ref, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (action_key, thread_id, str(kind), target, payload_json, external_ref, ts),
            )
            return cur.rowcount > 0

    def update_thread_status(
        self,
        thread_id: str,
        status: ThreadStatus,
        *,
        triaged_at: str | None = None,
        bucket: TriageBucket | None = None,
        project: str | None = None,
        file_relpath: str | None = None,
        updated_at: str = "",
    ) -> bool:
        ts = updated_at or _utc_now()
        sets = ["status = ?", "updated_at = ?"]
        params: list[str] = [status, ts]
        if triaged_at is not None:
            sets.append("triaged_at = ?")
            params.append(triaged_at)
        if bucket is not None:
            sets.append("bucket = ?")
            params.append(bucket)
        if project is not None:
            sets.append("project = ?")
            params.append(project)
        if file_relpath is not None:
            sets.append("file_relpath = ?")
            params.append(file_relpath)
        params.append(thread_id)
        with self.conn:
            cur = self.conn.execute(
                f"UPDATE threads SET {', '.join(sets)} WHERE thread_id = ?",
                params,
            )
            return cur.rowcount > 0

    def status_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM threads GROUP BY status"
        ).fetchall()
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    def rebuild_thread_index(self, entries: Iterable[Mapping[str, Any]]) -> int:
        now = _utc_now()
        records = [
            (
                str(e["thread_id"]),
                str(e["file_relpath"]),
                str(e.get("subject", "")),
                str(e.get("from_email", "")),
                str(e.get("from_name", "")),
                str(e.get("last_message_id", "")),
                str(e.get("last_date", "")),
                str(e.get("status", "new")),
                str(e.get("bucket", "")),
                str(e.get("project", "")),
                str(e.get("triaged_at", "")),
                str(e.get("updated_at") or now),
            )
            for e in entries
        ]
        with self.conn:
            self.conn.execute(
                "DELETE FROM threads WHERE NOT (status = 'muted' AND file_relpath LIKE '.muted/%')"
            )
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO threads (
                    thread_id, file_relpath, subject, from_email, from_name,
                    last_message_id, last_date, status, bucket, project,
                    triaged_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                records,
            )
        return len(records)
