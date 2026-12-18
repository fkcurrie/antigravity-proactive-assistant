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

CREATE TABLE IF NOT EXISTS deadlines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER,
    source TEXT NOT NULL,
    account TEXT NOT NULL,
    external_id TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT 'general',
    title TEXT NOT NULL,
    due_iso TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    nudged_48h INTEGER NOT NULL DEFAULT 0,
    nudged_24h INTEGER NOT NULL DEFAULT 0,
    conversation_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, account, external_id, due_iso)
);

CREATE INDEX IF NOT EXISTS idx_deadlines_status_due ON deadlines(status, due_iso ASC);

CREATE TABLE IF NOT EXISTS sender_feedback (
    sender_email TEXT PRIMARY KEY,
    domain TEXT NOT NULL DEFAULT '',
    dismissed_count INTEGER NOT NULL DEFAULT 0,
    acted_count INTEGER NOT NULL DEFAULT 0,
    consecutive_dismissals INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    muted_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sender_feedback_muted ON sender_feedback(muted, updated_at DESC);

CREATE TABLE IF NOT EXISTS history_audit_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_key TEXT NOT NULL,
    direction TEXT NOT NULL,
    account TEXT NOT NULL,
    thread_id_hex TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    counterparty TEXT NOT NULL,
    date_iso TEXT NOT NULL,
    last_sent_to_contact_iso TEXT NOT NULL DEFAULT '',
    gmail_url TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT 'general',
    priority TEXT NOT NULL DEFAULT 'medium',
    is_actionable INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    suggested_angle TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_key, direction, account, thread_id_hex)
);

CREATE INDEX IF NOT EXISTS idx_history_audit_run ON history_audit_items(run_key, is_actionable DESC, priority, date_iso DESC);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    thread_id_hex TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    item_id INTEGER,
    audit_id INTEGER,
    vendor TEXT NOT NULL,
    vendor_email TEXT NOT NULL DEFAULT '',
    vendor_key TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    invoice_number TEXT NOT NULL DEFAULT '',
    invoice_date_iso TEXT NOT NULL,
    due_date_iso TEXT NOT NULL DEFAULT '',
    amount_due REAL,
    currency TEXT NOT NULL DEFAULT 'CAD',
    payment_instructions TEXT NOT NULL DEFAULT '',
    payment_rail_hint TEXT NOT NULL DEFAULT 'email',
    status TEXT NOT NULL DEFAULT 'unpaid',
    amount_paid REAL NOT NULL DEFAULT 0.0,
    amount_remaining REAL,
    match_confidence TEXT NOT NULL DEFAULT '',
    match_reason TEXT NOT NULL DEFAULT '',
    proof_json TEXT NOT NULL DEFAULT '[]',
    manual_override INTEGER NOT NULL DEFAULT 0,
    manual_note TEXT NOT NULL DEFAULT '',
    gmail_url TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT 'finance-bills',
    conversation_id TEXT,
    pdf_extracted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(account, thread_id_hex)
);

CREATE INDEX IF NOT EXISTS idx_invoices_status_date ON invoices(status, invoice_date_iso DESC);
CREATE INDEX IF NOT EXISTS idx_invoices_vendor_key ON invoices(vendor_key, invoice_date_iso DESC);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    """Thread-safe WAL-mode SQLite persistence for proactive scanner & MCP server."""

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
            if "snoozed_until" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN snoozed_until TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_items_topic ON items(topic, updated_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_items_snoozed ON items(status, snoozed_until)")

    def upsert_if_changed(self, item: ActionItem) -> tuple[bool, int]:
        """Insert a new item or reactivate an existing one only if its fingerprint changed.

        Returns `(is_actionable_change, row_id)`.
        """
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
                # Content changed (e.g., new reply in thread or new Drive comment):
                # reactivate unless explicitly muted/dismissed on identical scope.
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
        snoozed_until: str | None = None,
        record_feedback: bool = True,
        auto_mute_threshold: int = 3,
    ) -> bool:
        now = _now_iso()
        existing = self.get_item(item_id)
        resolved_snooze = snoozed_until
        if status == ItemStatus.SNOOZED and not resolved_snooze:
            resolved_snooze = _parse_snooze_from_notes(notes)
        elif status != ItemStatus.SNOOZED:
            resolved_snooze = None

        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE items
                SET status = ?,
                    draft_ref = COALESCE(?, draft_ref),
                    notes = COALESCE(?, notes),
                    snoozed_until = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (status.value, draft_ref, notes, resolved_snooze, now, item_id),
            )
            updated = cur.rowcount > 0

        if updated and existing is not None:
            if status in {ItemStatus.DONE, ItemStatus.DISMISSED}:
                self.resolve_deadlines_for_external(
                    str(existing.get("source") or ""),
                    str(existing.get("account") or ""),
                    str(existing.get("external_id") or ""),
                    new_status="resolved" if status == ItemStatus.DONE else "dismissed",
                )
            if record_feedback:
                ctx = existing.get("context") or {}
                sender_email = str(
                    ctx.get("sender_email") or ctx.get("last_modifying_user_email") or ""
                ).strip().lower()
                if sender_email and "@" in sender_email:
                    if status == ItemStatus.DISMISSED:
                        self.record_sender_feedback(
                            sender_email,
                            outcome="dismissed",
                            auto_mute_threshold=auto_mute_threshold,
                        )
                    elif status == ItemStatus.DONE:
                        self.record_sender_feedback(
                            sender_email,
                            outcome="acted",
                            auto_mute_threshold=auto_mute_threshold,
                        )
        return updated

    def list_active_email_items(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return open/in-flight email items eligible for external-reply auto-resolution."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM items
                WHERE source = 'email' AND status IN ('new', 'dispatched', 'drafted')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["context"] = json.loads(d.pop("context_json", "{}"))
            results.append(d)
        return results

    def list_due_snoozes(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return snoozed items whose snoozed_until timestamp has arrived."""
        now = _now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM items
                WHERE status = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?
                ORDER BY snoozed_until ASC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["context"] = json.loads(d.pop("context_json", "{}"))
            out.append(d)
        return out

    def clear_snooze_and_redispatch(self, item_id: int, conversation_id: str | None = None) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET status = 'dispatched',
                    snoozed_until = NULL,
                    conversation_id = COALESCE(?, conversation_id),
                    updated_at = ?
                WHERE id = ?
                """,
                (conversation_id, now, item_id),
            )

    # ── Commitments & Deadlines ─────────────────────────────────────────────

    def upsert_deadline(
        self,
        *,
        item_id: int | None,
        source: str,
        account: str,
        external_id: str,
        topic: str,
        title: str,
        due_iso: str,
        summary: str = "",
        conversation_id: str | None = None,
    ) -> int:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO deadlines (
                    item_id, source, account, external_id, topic, title, due_iso,
                    summary, status, conversation_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                ON CONFLICT(source, account, external_id, due_iso) DO UPDATE SET
                    item_id = COALESCE(excluded.item_id, deadlines.item_id),
                    topic = excluded.topic,
                    title = excluded.title,
                    summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE deadlines.summary END,
                    conversation_id = COALESCE(excluded.conversation_id, deadlines.conversation_id),
                    updated_at = excluded.updated_at
                """,
                (
                    item_id,
                    source,
                    account,
                    external_id,
                    topic,
                    title,
                    due_iso,
                    summary,
                    conversation_id,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT id FROM deadlines
                WHERE source = ? AND account = ? AND external_id = ? AND due_iso = ?
                """,
                (source, account, external_id, due_iso),
            ).fetchone()
            return int(row["id"]) if row else int(cur.lastrowid)

    def list_deadlines(self, *, status: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status == "all":
                rows = conn.execute(
                    "SELECT * FROM deadlines ORDER BY due_iso ASC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM deadlines WHERE status = ? ORDER BY due_iso ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def mark_deadline_nudged(self, deadline_id: int, window_hours: int) -> None:
        col = "nudged_24h" if window_hours <= 24 else "nudged_48h"
        with self._connect() as conn:
            conn.execute(
                f"UPDATE deadlines SET {col} = 1, updated_at = ? WHERE id = ?",
                (_now_iso(), deadline_id),
            )

    def update_deadline_status(self, deadline_id: int, status: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE deadlines SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), deadline_id),
            )
            return cur.rowcount > 0

    def resolve_deadlines_for_external(
        self,
        source: str,
        account: str,
        external_id: str,
        *,
        new_status: str = "resolved",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE deadlines
                SET status = ?, updated_at = ?
                WHERE source = ? AND account = ? AND external_id = ? AND status = 'open'
                """,
                (new_status, _now_iso(), source, account, external_id),
            )
            return int(cur.rowcount)

    # ── Self-Tuning Sender Feedback ─────────────────────────────────────────

    def record_sender_feedback(
        self,
        sender_email: str,
        *,
        outcome: str,
        auto_mute_threshold: int = 3,
    ) -> dict[str, Any]:
        addr = sender_email.strip().lower()
        domain = addr.split("@", 1)[1] if "@" in addr else ""
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sender_feedback WHERE sender_email = ?", (addr,)
            ).fetchone()
            dismissed = int(row["dismissed_count"]) if row else 0
            acted = int(row["acted_count"]) if row else 0
            consec = int(row["consecutive_dismissals"]) if row else 0
            muted = int(row["muted"]) if row else 0
            muted_reason = str(row["muted_reason"]) if row else ""

            if outcome == "dismissed":
                dismissed += 1
                consec += 1
                if consec >= auto_mute_threshold and acted == 0:
                    muted = 1
                    muted_reason = f"auto_muted_after_{consec}_consecutive_dismissals"
            elif outcome == "acted":
                acted += 1
                consec = 0
                muted = 0
                muted_reason = ""

            conn.execute(
                """
                INSERT INTO sender_feedback (
                    sender_email, domain, dismissed_count, acted_count,
                    consecutive_dismissals, muted, muted_reason, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sender_email) DO UPDATE SET
                    domain = excluded.domain,
                    dismissed_count = excluded.dismissed_count,
                    acted_count = excluded.acted_count,
                    consecutive_dismissals = excluded.consecutive_dismissals,
                    muted = excluded.muted,
                    muted_reason = excluded.muted_reason,
                    updated_at = excluded.updated_at
                """,
                (addr, domain, dismissed, acted, consec, muted, muted_reason, now),
            )
            out = conn.execute(
                "SELECT * FROM sender_feedback WHERE sender_email = ?", (addr,)
            ).fetchone()
            return dict(out) if out else {}

    def list_muted_senders(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT sender_email FROM sender_feedback WHERE muted = 1"
            ).fetchall()
        return {str(r["sender_email"]).lower() for r in rows}

    def set_sender_muted(self, sender_email: str, *, muted: bool, reason: str = "") -> bool:
        addr = sender_email.strip().lower()
        domain = addr.split("@", 1)[1] if "@" in addr else ""
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sender_feedback (
                    sender_email, domain, dismissed_count, acted_count,
                    consecutive_dismissals, muted, muted_reason, updated_at
                )
                VALUES (?, ?, 0, 0, 0, ?, ?, ?)
                ON CONFLICT(sender_email) DO UPDATE SET
                    muted = excluded.muted,
                    muted_reason = excluded.muted_reason,
                    consecutive_dismissals = CASE WHEN excluded.muted = 0 THEN 0 ELSE sender_feedback.consecutive_dismissals END,
                    updated_at = excluded.updated_at
                """,
                (addr, domain, 1 if muted else 0, reason or ("manual_mute" if muted else ""), now),
            )
            return True

    def list_sender_feedback(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sender_feedback
                ORDER BY muted DESC, dismissed_count DESC, acted_count DESC, updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def feedback_prompt_summary(self, max_signals: int = 15) -> list[dict[str, Any]]:
        """Compact sender preference signals for Stage 2 Gemini 4 soft calibration."""
        if max_signals <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sender_email, domain, dismissed_count, acted_count, consecutive_dismissals, muted
                FROM sender_feedback
                WHERE dismissed_count > 0 OR acted_count > 0
                ORDER BY (dismissed_count + acted_count) DESC, updated_at DESC
                LIMIT ?
                """,
                (max_signals,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Resumable Multi-Year History Audit ──────────────────────────────────

    def has_history_audit_thread(
        self, run_key: str, direction: str, account: str, thread_id_hex: str
    ) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM history_audit_items
                WHERE run_key = ? AND direction = ? AND account = ? AND thread_id_hex = ?
                """,
                (run_key, direction, account, thread_id_hex.lower()),
            ).fetchone()
            return row is not None

    def upsert_history_audit_item(
        self,
        *,
        run_key: str,
        direction: str,
        account: str,
        thread_id_hex: str,
        message_id: str,
        subject: str,
        counterparty: str,
        date_iso: str,
        last_sent_to_contact_iso: str,
        gmail_url: str,
        topic: str,
        priority: str,
        is_actionable: bool,
        category: str,
        reason: str,
        suggested_angle: str,
        snippet: str,
    ) -> int:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO history_audit_items (
                    run_key, direction, account, thread_id_hex, message_id, subject,
                    counterparty, date_iso, last_sent_to_contact_iso, gmail_url, topic,
                    priority, is_actionable, category, reason, suggested_angle, snippet,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                ON CONFLICT(run_key, direction, account, thread_id_hex) DO UPDATE SET
                    last_sent_to_contact_iso = excluded.last_sent_to_contact_iso,
                    topic = excluded.topic,
                    priority = excluded.priority,
                    is_actionable = excluded.is_actionable,
                    category = excluded.category,
                    reason = excluded.reason,
                    suggested_angle = excluded.suggested_angle,
                    updated_at = excluded.updated_at
                """,
                (
                    run_key,
                    direction,
                    account,
                    thread_id_hex.lower(),
                    message_id,
                    subject,
                    counterparty,
                    date_iso,
                    last_sent_to_contact_iso,
                    gmail_url,
                    topic,
                    priority,
                    1 if is_actionable else 0,
                    category,
                    reason,
                    suggested_angle,
                    snippet[:500],
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT id FROM history_audit_items
                WHERE run_key = ? AND direction = ? AND account = ? AND thread_id_hex = ?
                """,
                (run_key, direction, account, thread_id_hex.lower()),
            ).fetchone()
            return int(row["id"]) if row else int(cur.lastrowid)

    def list_history_audit_items(
        self,
        run_key: str,
        *,
        actionable_only: bool = True,
        direction: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses = ["run_key = ?"]
        params: list[Any] = [run_key]
        if actionable_only:
            clauses.append("is_actionable = 1")
        if direction:
            clauses.append("direction = ?")
            params.append(direction)
        where = " AND ".join(clauses)
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM history_audit_items
                WHERE {where}
                ORDER BY
                    CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    date_iso DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["is_actionable"] = bool(d["is_actionable"])
            out.append(d)
        return out

    def get_history_audit_item(self, audit_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM history_audit_items WHERE id = ?", (audit_id,)
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["is_actionable"] = bool(d["is_actionable"])
        return d

    def update_history_audit_status(self, audit_id: int, status: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE history_audit_items SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), audit_id),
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

    # ── Open Invoices Ledger ─────────────────────────────────────────────────

    def upsert_invoice(
        self,
        *,
        account: str,
        thread_id_hex: str,
        vendor: str,
        subject: str,
        invoice_date_iso: str,
        message_id: str = "",
        item_id: int | None = None,
        audit_id: int | None = None,
        vendor_email: str = "",
        vendor_key: str = "",
        invoice_number: str = "",
        due_date_iso: str = "",
        amount_due: float | None = None,
        currency: str = "CAD",
        payment_instructions: str = "",
        payment_rail_hint: str = "email",
        status: str = "unpaid",
        amount_paid: float = 0.0,
        amount_remaining: float | None = None,
        match_confidence: str = "",
        match_reason: str = "",
        proof: list[dict[str, Any]] | None = None,
        gmail_url: str = "",
        topic: str = "finance-bills",
        conversation_id: str | None = None,
        pdf_extracted: bool = False,
    ) -> int:
        """Insert or update an invoice ledger row while strictly preserving any manual user override."""
        now = _now_iso()
        proof_str = json.dumps(proof or [], ensure_ascii=False)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, manual_override, status, amount_paid, amount_remaining, pdf_extracted, amount_due, invoice_number, due_date_iso, payment_instructions FROM invoices WHERE account = ? AND thread_id_hex = ?",
                (account, thread_id_hex),
            ).fetchone()
            if existing is not None:
                eff_amount_due = amount_due if amount_due is not None else existing["amount_due"]
                eff_inv_num = invoice_number or existing["invoice_number"]
                eff_due = due_date_iso or existing["due_date_iso"]
                eff_instr = payment_instructions or existing["payment_instructions"]
                eff_pdf = 1 if (pdf_extracted or existing["pdf_extracted"]) else 0

                if int(existing["manual_override"] or 0) == 1:
                    # Preserve user's manual paid/dismissed override; only enrich metadata
                    conn.execute(
                        """
                        UPDATE invoices
                        SET item_id = COALESCE(?, item_id),
                            audit_id = COALESCE(?, audit_id),
                            vendor = ?,
                            vendor_email = COALESCE(NULLIF(?, ''), vendor_email),
                            vendor_key = COALESCE(NULLIF(?, ''), vendor_key),
                            invoice_number = ?,
                            due_date_iso = ?,
                            amount_due = ?,
                            payment_instructions = ?,
                            gmail_url = COALESCE(NULLIF(?, ''), gmail_url),
                            conversation_id = COALESCE(?, conversation_id),
                            pdf_extracted = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            item_id,
                            audit_id,
                            vendor,
                            vendor_email,
                            vendor_key,
                            eff_inv_num,
                            eff_due,
                            eff_amount_due,
                            eff_instr,
                            gmail_url,
                            conversation_id,
                            eff_pdf,
                            now,
                            existing["id"],
                        ),
                    )
                    return int(existing["id"])

                conn.execute(
                    """
                    UPDATE invoices
                    SET message_id = COALESCE(NULLIF(?, ''), message_id),
                        item_id = COALESCE(?, item_id),
                        audit_id = COALESCE(?, audit_id),
                        vendor = ?,
                        vendor_email = COALESCE(NULLIF(?, ''), vendor_email),
                        vendor_key = COALESCE(NULLIF(?, ''), vendor_key),
                        subject = ?,
                        invoice_number = ?,
                        invoice_date_iso = COALESCE(NULLIF(?, ''), invoice_date_iso),
                        due_date_iso = ?,
                        amount_due = ?,
                        currency = ?,
                        payment_instructions = ?,
                        payment_rail_hint = ?,
                        status = ?,
                        amount_paid = ?,
                        amount_remaining = ?,
                        match_confidence = ?,
                        match_reason = ?,
                        proof_json = ?,
                        gmail_url = COALESCE(NULLIF(?, ''), gmail_url),
                        topic = ?,
                        conversation_id = COALESCE(?, conversation_id),
                        pdf_extracted = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        message_id,
                        item_id,
                        audit_id,
                        vendor,
                        vendor_email,
                        vendor_key,
                        subject,
                        eff_inv_num,
                        invoice_date_iso,
                        eff_due,
                        eff_amount_due,
                        currency,
                        eff_instr,
                        payment_rail_hint,
                        status,
                        round(float(amount_paid), 2),
                        round(float(amount_remaining), 2) if amount_remaining is not None else None,
                        match_confidence,
                        match_reason,
                        proof_str,
                        gmail_url,
                        topic,
                        conversation_id,
                        eff_pdf,
                        now,
                        existing["id"],
                    ),
                )
                return int(existing["id"])

            cur = conn.execute(
                """
                INSERT INTO invoices (
                    account, thread_id_hex, message_id, item_id, audit_id,
                    vendor, vendor_email, vendor_key, subject, invoice_number,
                    invoice_date_iso, due_date_iso, amount_due, currency,
                    payment_instructions, payment_rail_hint, status,
                    amount_paid, amount_remaining, match_confidence, match_reason,
                    proof_json, gmail_url, topic, conversation_id, pdf_extracted,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    thread_id_hex,
                    message_id,
                    item_id,
                    audit_id,
                    vendor,
                    vendor_email,
                    vendor_key,
                    subject,
                    invoice_number,
                    invoice_date_iso,
                    due_date_iso,
                    amount_due,
                    currency,
                    payment_instructions,
                    payment_rail_hint,
                    status,
                    round(float(amount_paid), 2),
                    round(float(amount_remaining), 2) if amount_remaining is not None else None,
                    match_confidence,
                    match_reason,
                    proof_str,
                    gmail_url,
                    topic,
                    conversation_id,
                    1 if pdf_extracted else 0,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def _hydrate_invoice(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["proof"] = json.loads(d.pop("proof_json", "[]") or "[]")
        d["manual_override"] = bool(d.get("manual_override"))
        d["pdf_extracted"] = bool(d.get("pdf_extracted"))
        return d

    def get_invoice(self, invoice_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return self._hydrate_invoice(row) if row is not None else None

    def get_invoice_by_thread(self, account: str, thread_id_hex: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM invoices WHERE account = ? AND thread_id_hex = ?",
                (account, thread_id_hex),
            ).fetchone()
        return self._hydrate_invoice(row) if row is not None else None

    def list_invoices(
        self,
        *,
        status: str = "open",
        active_months: int | None = None,
        vendor: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        st = (status or "open").strip().lower()
        if st == "open":
            where.append("status IN ('unpaid', 'partial')")
        elif st == "actionable":
            where.append("status IN ('unpaid', 'partial', 'offline_verify')")
        elif st != "all":
            where.append("status = ?")
            params.append(st)

        if active_months is not None and active_months > 0:
            cutoff = (datetime.now(UTC) - timedelta(days=active_months * 30)).isoformat()
            where.append("invoice_date_iso >= ?")
            params.append(cutoff)

        if vendor.strip():
            like = f"%{vendor.strip().lower()}%"
            where.append("(LOWER(vendor) LIKE ? OR LOWER(vendor_key) LIKE ? OR LOWER(subject) LIKE ?)")
            params.extend([like, like, like])

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        sql = f"""
            SELECT * FROM invoices
            {clause}
            ORDER BY
                CASE status
                    WHEN 'partial' THEN 0
                    WHEN 'unpaid' THEN 1
                    WHEN 'offline_verify' THEN 2
                    WHEN 'paid' THEN 3
                    ELSE 4
                END ASC,
                invoice_date_iso DESC
            LIMIT ?
        """
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._hydrate_invoice(r) for r in rows]

    def mark_invoice_manual(
        self,
        invoice_id: int,
        *,
        status: str = "paid",
        note: str = "",
    ) -> dict[str, Any] | None:
        """Persistently mark an invoice paid/dismissed/unpaid (survives future automated rescans)."""
        now = _now_iso()
        st = status.strip().lower()
        manual_flag = 0 if st == "unpaid" else 1
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
            if row is None:
                return None
            amt_due = row["amount_due"]
            amt_paid = float(amt_due) if (st == "paid" and amt_due is not None) else float(row["amount_paid"] or 0.0)
            amt_rem = 0.0 if st == "paid" else (float(amt_due) if (st == "unpaid" and amt_due is not None) else row["amount_remaining"])
            conn.execute(
                """
                UPDATE invoices
                SET status = ?,
                    amount_paid = ?,
                    amount_remaining = ?,
                    manual_override = ?,
                    manual_note = ?,
                    match_confidence = CASE WHEN ? = 'paid' THEN 'manual' ELSE match_confidence END,
                    match_reason = CASE WHEN ? != '' THEN ? ELSE match_reason END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    st,
                    round(amt_paid, 2),
                    round(amt_rem, 2) if amt_rem is not None else None,
                    manual_flag,
                    note.strip(),
                    st,
                    note.strip(),
                    f"Manually marked {st}: {note.strip()}" if note.strip() else f"Manually marked {st}",
                    now,
                    invoice_id,
                ),
            )
            # Also resolve any linked proactive item & open deadlines
            if st in {"paid", "dismissed"} and row["item_id"]:
                conn.execute(
                    "UPDATE deadlines SET status = 'resolved', updated_at = ? WHERE item_id = ? AND status = 'open'",
                    (now, int(row["item_id"])),
                )
            if st == "paid" and row["audit_id"]:
                conn.execute(
                    "UPDATE history_audit_items SET status = 'paid_verified', updated_at = ? WHERE id = ?",
                    (now, int(row["audit_id"])),
                )
            updated = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return self._hydrate_invoice(updated) if updated is not None else None

    def mark_invoice_by_item_id(
        self,
        item_id: int,
        *,
        status: str = "paid",
        note: str = "",
        manual: bool = False,
    ) -> bool:
        """Sync invoice ledger status when a linked proactive action item is marked paid/done."""
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM invoices WHERE item_id = ?", (item_id,)).fetchone()
        if row is None:
            return False
        if manual:
            return self.mark_invoice_manual(int(row["id"]), status=status, note=note) is not None
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE invoices
                SET status = ?,
                    amount_remaining = CASE WHEN ? = 'paid' THEN 0.0 ELSE amount_remaining END,
                    match_reason = CASE WHEN ? != '' THEN ? ELSE match_reason END,
                    updated_at = ?
                WHERE id = ? AND manual_override = 0
                """,
                (status, status, note.strip(), note.strip(), now, int(row["id"])),
            )
        return True

    def get_vendor_open_balance(
        self,
        vendor_key: str,
        *,
        exclude_thread_id_hex: str = "",
    ) -> dict[str, Any]:
        """Return count and total open/partial balance for other invoices from the same vendor."""
        if not vendor_key:
            return {"count": 0, "total_remaining": 0.0, "invoices": []}
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, invoice_number, invoice_date_iso, status, amount_due, amount_paid, amount_remaining, gmail_url
                FROM invoices
                WHERE vendor_key = ?
                  AND status IN ('unpaid', 'partial')
                  AND thread_id_hex != ?
                ORDER BY invoice_date_iso DESC
                LIMIT 10
                """,
                (vendor_key, exclude_thread_id_hex),
            ).fetchall()
        total_rem = 0.0
        inv_list: list[dict[str, Any]] = []
        for r in rows:
            rem = r["amount_remaining"] if r["amount_remaining"] is not None else r["amount_due"]
            if rem is not None:
                total_rem += float(rem)
            inv_list.append(
                {
                    "id": int(r["id"]),
                    "invoice_number": r["invoice_number"],
                    "date": str(r["invoice_date_iso"] or "")[:10],
                    "status": r["status"],
                    "remaining": round(float(rem), 2) if rem is not None else None,
                    "gmail_url": r["gmail_url"],
                }
            )
        return {
            "count": len(inv_list),
            "total_remaining": round(total_rem, 2),
            "invoices": inv_list,
        }


def _parse_snooze_from_notes(notes: str | None) -> str | None:
    """Extract ISO snooze target from notes (e.g. 'snooze_until=2026-12-21T09:00:00Z' or 'snooze:3d')."""
    if not notes:
        return (datetime.now(UTC) + timedelta(days=3)).isoformat()
    import re

    m_iso = re.search(r"snooze_until\s*=\s*([^\s,;]+)", notes, re.IGNORECASE)
    if m_iso:
        raw = m_iso.group(1).strip()
        try:
            if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
                dt = datetime.fromisoformat(f"{raw}T14:00:00+00:00")
            else:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except ValueError:
            pass
    m_rel = re.search(r"(?:snooze[:\s]+)?(\d+)\s*([dhw])\b", notes, re.IGNORECASE)
    if m_rel:
        qty = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        delta = timedelta(hours=qty) if unit == "h" else timedelta(days=qty * (7 if unit == "w" else 1))
        return (datetime.now(UTC) + delta).isoformat()
    return (datetime.now(UTC) + timedelta(days=3)).isoformat()


def priority_rank(priority: Priority) -> int:
    return {Priority.HIGH: 0, Priority.MEDIUM: 1, Priority.LOW: 2}[priority]
