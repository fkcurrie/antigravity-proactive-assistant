"""SQLite WAL state store for deduplicating proactive action items and tracking runs."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from proactive_assistant.config import ensure_secure_dir
from proactive_assistant.models import ActionItem, ItemStatus, Priority, ScanSummary, SourceKind

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    account TEXT NOT NULL,
    external_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    priority TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT 'general',
    recommended_action TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    context_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'new',
    conversation_id TEXT,
    draft_ref TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    dispatched_at TEXT,
    UNIQUE(source, account, external_id)
);

CREATE INDEX IF NOT EXISTS idx_items_status_updated ON items(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_dispatched_at ON items(dispatched_at);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    scanned_json TEXT NOT NULL,
    new_actionable INTEGER NOT NULL,
    dispatched INTEGER NOT NULL,
    skipped_dedupe INTEGER NOT NULL,
    skipped_filtered INTEGER NOT NULL,
    skipped_rate_limit INTEGER NOT NULL,
    errors_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    """Thread-safe WAL-mode SQLite persistence for the proactive scanner & MCP server."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        ensure_secure_dir(db_path.parent)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
            if "topic" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN topic TEXT NOT NULL DEFAULT 'general'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_items_topic ON items(topic, updated_at DESC)")

    def upsert_if_changed(self, item: ActionItem) -> tuple[bool, int]:
        """Insert a new item or reactivate an existing one only if its fingerprint changed."""
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, fingerprint, status
                FROM items
                WHERE source = ? AND account = ? AND external_id = ?
                """,
                (item.source.value, item.account, item.external_id),
            ).fetchone()

            if row is not None:
                if row["fingerprint"] == item.fingerprint:
                    return False, int(row["id"])
                conn.execute(
                    """
                    UPDATE items
                    SET fingerprint = ?,
                        title = ?,
                        summary = ?,
                        priority = ?,
                        topic = ?,
                        recommended_action = ?,
                        url = ?,
                        context_json = ?,
                        status = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item.fingerprint,
                        item.title,
                        item.summary,
                        item.priority.value,
                        item.topic,
                        item.recommended_action,
                        item.url,
                        json.dumps(item.context, ensure_ascii=False),
                        ItemStatus.NEW.value,
                        now,
                        row["id"],
                    ),
                )
                return True, int(row["id"])

            cur = conn.execute(
                """
                INSERT INTO items (
                    source, account, external_id, fingerprint, title, summary,
                    priority, topic, recommended_action, url, context_json, status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.source.value,
                    item.account,
                    item.external_id,
                    item.fingerprint,
                    item.title,
                    item.summary,
                    item.priority.value,
                    item.topic,
                    item.recommended_action,
                    item.url,
                    json.dumps(item.context, ensure_ascii=False),
                    ItemStatus.NEW.value,
                    now,
                    now,
                ),
            )
            return True, int(cur.lastrowid)

    def has_fingerprint(self, source: SourceKind, account: str, external_id: str, fingerprint: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT fingerprint FROM items
                WHERE source = ? AND account = ? AND external_id = ?
                """,
                (source.value, account, external_id),
            ).fetchone()
            return bool(row is not None and row["fingerprint"] == fingerprint)

    def mark_dispatched(
        self,
        item_id: int,
        conversation_id: str | None,
        notes: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET status = ?,
                    conversation_id = COALESCE(?, conversation_id),
                    notes = COALESCE(?, notes),
                    dispatched_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (ItemStatus.DISPATCHED.value, conversation_id, notes, now, now, item_id),
            )

    def update_status(
        self,
        item_id: int,
        status: ItemStatus,
        *,
        draft_ref: str | None = None,
        notes: str | None = None,
    ) -> bool:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE items
                SET status = ?,
                    draft_ref = COALESCE(?, draft_ref),
                    notes = COALESCE(?, notes),
                    updated_at = ?
                WHERE id = ?
                """,
                (status.value, draft_ref, notes, now, item_id),
            )
            return cur.rowcount > 0

    def count_dispatches_since(self, hours: int = 24) -> int:
        cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM items WHERE dispatched_at IS NOT NULL AND dispatched_at >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_items(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        topic: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)
        if topic and topic != "all":
            clauses.append("topic = ?")
            params.append(topic)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM items
            {where}
            ORDER BY
                CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                updated_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["context"] = json.loads(item.pop("context_json", "{}"))
            results.append(item)
        return results

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["context"] = json.loads(d.pop("context_json", "{}"))
        return d

    def record_run(self, summary: ScanSummary) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    started_at, finished_at, dry_run, scanned_json,
                    new_actionable, dispatched, skipped_dedupe,
                    skipped_filtered, skipped_rate_limit, errors_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    summary.started_at.isoformat(),
                    summary.finished_at.isoformat(),
                    1 if summary.dry_run else 0,
                    json.dumps(summary.scanned_counts),
                    summary.new_actionable,
                    summary.dispatched,
                    summary.skipped_dedupe,
                    summary.skipped_filtered,
                    summary.skipped_rate_limit,
                    json.dumps(summary.errors),
                ),
            )

    def recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["scanned"] = json.loads(d.pop("scanned_json", "{}"))
            d["errors"] = json.loads(d.pop("errors_json", "[]"))
            d["dry_run"] = bool(d["dry_run"])
            out.append(d)
        return out

    def get_checkpoint(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM checkpoints WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_checkpoint(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, _now_iso()),
            )


def priority_rank(priority: Priority) -> int:
    return {Priority.HIGH: 0, Priority.MEDIUM: 1, Priority.LOW: 2}[priority]
