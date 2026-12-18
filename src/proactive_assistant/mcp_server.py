"""Strictly read-only + draft-only stdio MCP server for the Antigravity Proactive Assistant plugin.

By construction, this server exposes ZERO tools for sending email, sharing or deleting
Google Drive files, posting live Drive comments, or mutating Google Calendar events.
"""

from __future__ import annotations

import json
import os
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]

from proactive_assistant.config import AppConfig, EmailAccountConfig, load_config
from proactive_assistant.connectors.gmail_imap import (
    get_thread_messages,
    search_account_mail,
    stage_reply_draft,
)
from proactive_assistant.connectors.google_workspace import (
    get_drive_file_content as _get_drive_file_content,
)
from proactive_assistant.connectors.google_workspace import (
    list_drive_comments as _list_drive_comments,
)
from proactive_assistant.connectors.google_workspace import (
    scan_upcoming_calendar_events,
)
from proactive_assistant.connectors.google_workspace import (
    search_drive_files as _search_drive_files,
)
from proactive_assistant.dispatcher import archive_conversation_if_available
from proactive_assistant.models import ItemStatus
from proactive_assistant.persona import load_contacts_directory
from proactive_assistant.state import StateStore

mcp = MCPServer(
    "proactive-assistant",
    instructions=(
        "Standalone read-and-draft MCP server for Gmail (multi-account IMAP), "
        "Google Drive/Docs/Sheets (read-only), Google Calendar (read-only), and the "
        "proactive action queue. Never sends emails or mutates Drive/Calendar."
    ),
)


def _get_cfg_and_store() -> tuple[AppConfig, StateStore]:
    cfg, _ = load_config()
    return cfg, StateStore(cfg.resolved_db_path())


def _resolve_email_account(cfg: AppConfig, selector: str | None) -> EmailAccountConfig:
    if not cfg.email.accounts:
        raise ValueError(
            "No email accounts configured. Run `proactive-assistant add-account` or `/proactive-setup`."
        )
    target = (selector or cfg.default_draft_account()).strip().lower()
    for acc in cfg.email.accounts:
        if acc.email.lower() == target or acc.name.lower() == target:
            return acc
    available = ", ".join(f"{a.name} ({a.email})" for a in cfg.email.accounts)
    raise ValueError(f"Unknown email account '{selector}'. Configured accounts: {available}")


def _to_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, default=str)


@mcp.tool()
def list_pending_items(
    status: str = "all",
    source: str = "all",
    topic: str = "all",
    limit: int = 25,
) -> str:
    """List proactive action items tracked in the standalone SQLite queue.

    Args:
        status: Filter by status ("all", "new", "dispatched", "drafted", "snoozed", "done", "dismissed", "skipped").
        source: Filter by source ("all", "email", "drive", "calendar", "local_file").
        topic: Filter by topic group slug (e.g. "all", "work-projects", "finance-bills", "home-personal", "meetings-prep", "general").
        limit: Maximum number of rows to return (1-100).
    """
    _, store = _get_cfg_and_store()
    clamped = max(1, min(limit, 100))
    items = store.list_items(status=status, source=source, topic=topic, limit=clamped)
    return _to_json({"count": len(items), "items": items})


@mcp.tool()
def get_item_details(item_id: int) -> str:
    """Return full stored metadata and context for a single proactive action item."""
    _, store = _get_cfg_and_store()
    item = store.get_item(item_id)
    if item is None:
        return _to_json({"error": f"Item #{item_id} not found."})
    return _to_json(item)


@mcp.tool()
def update_item_status(
    item_id: int,
    status: str,
    draft_ref: str = "",
    notes: str = "",
) -> str:
    """Update the lifecycle status of a proactive action item (e.g. 'drafted', 'done', 'dismissed').

    Args:
        item_id: Numeric ID of the item in SQLite.
        status: One of 'new', 'dispatched', 'drafted', 'snoozed', 'done', 'dismissed', 'skipped'.
        draft_ref: Optional clickable Gmail draft URL or artifact path.
        notes: Optional short summary (for snooze, include e.g. 'snooze:3d' or 'snooze_until=2026-12-21T14:00:00Z').
    """
    cfg, store = _get_cfg_and_store()
    try:
        parsed_status = ItemStatus(status.strip().lower())
    except ValueError:
        valid = ", ".join(s.value for s in ItemStatus)
        return _to_json({"error": f"Invalid status '{status}'. Valid values: {valid}"})

    existing = store.get_item(item_id)
    ok = store.update_status(
        item_id,
        parsed_status,
        draft_ref=draft_ref.strip() or None,
        notes=notes.strip() or None,
        record_feedback=cfg.feedback.enabled,
        auto_mute_threshold=cfg.feedback.auto_mute_threshold,
    )
    # Sync persistent Open Invoices Ledger when a linked invoice item is marked paid/done or dismissed
    if ok and parsed_status == ItemStatus.DONE:
        low_notes = notes.strip().lower()
        if low_notes.startswith(("paid", "manual_paid", "already_paid")):
            is_manual = low_notes.startswith(("paid", "manual_paid"))
            store.mark_invoice_by_item_id(item_id, status="paid", note=notes.strip(), manual=is_manual)
    elif ok and parsed_status == ItemStatus.DISMISSED:
        store.mark_invoice_by_item_id(item_id, status="dismissed", note=notes.strip(), manual=True)
    archived_conv = False
    if (
        ok
        and parsed_status in {ItemStatus.DONE, ItemStatus.DISMISSED, ItemStatus.SNOOZED}
        and cfg.scanner.auto_archive_resolved_background_runs
    ):
        conv_id = str(
            (existing.get("conversation_id") if existing else "")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        )
        if conv_id:
            archived_conv = archive_conversation_if_available(conv_id)

    updated_row = store.get_item(item_id)
    return _to_json(
        {
            "updated": ok,
            "item_id": item_id,
            "status": parsed_status.value,
            "snoozed_until": updated_row.get("snoozed_until") if updated_row else None,
            "archived_conversation": archived_conv,
        }
    )


@mcp.tool()
def get_scanner_status(recent_runs_limit: int = 5) -> str:
    """Inspect proactive scanner health, upcoming deadlines, snoozes, persona/contacts status, and feedback mutes."""
    cfg, store = _get_cfg_and_store()
    all_items = store.list_items(status="all", limit=500)
    by_status: dict[str, int] = {}
    for it in all_items:
        st = str(it.get("status", "unknown"))
        by_status[st] = by_status.get(st, 0) + 1
    muted = sorted(store.list_muted_senders())
    contacts_dir = load_contacts_directory(cfg)
    snoozed = [
        {
            "id": it["id"],
            "title": it["title"],
            "topic": it.get("topic"),
            "snoozed_until": it.get("snoozed_until"),
        }
        for it in store.list_items(status="snoozed", limit=15)
    ]
    open_invoices = store.list_invoices(status="open", active_months=18, limit=20)
    all_invoices = store.list_invoices(status="all", limit=500)
    inv_counts: dict[str, int] = {}
    for inv in all_invoices:
        ist = str(inv.get("status", "unknown"))
        inv_counts[ist] = inv_counts.get(ist, 0) + 1
    return _to_json(
        {
            "state_db_path": str(cfg.resolved_db_path()),
            "configured_email_accounts": [a.email for a in cfg.email.accounts if a.enabled],
            "google_workspace_enabled": cfg.google_workspace.enabled,
            "persona_configured": cfg.resolved_persona_path().exists(),
            "contacts_count": len(contacts_dir.contacts),
            "dispatches_last_24h": store.count_dispatches_since(hours=24),
            "max_dispatches_per_day": cfg.scanner.max_dispatches_per_day,
            "items_by_status": by_status,
            "open_deadlines": store.list_deadlines(status="open", limit=15),
            "open_invoices": open_invoices,
            "invoices_by_status": inv_counts,
            "snoozed_items": snoozed,
            "muted_senders_count": len(muted),
            "muted_senders": muted[:25],
            "recent_runs": store.recent_runs(limit=max(1, min(recent_runs_limit, 25))),
        }
    )


@mcp.tool()
def search_mail(
    query: str,
    account: str = "",
    limit: int = 8,
) -> str:
    """Search Gmail read-only using Gmail search syntax (X-GM-RAW) without changing read/unread flags.

    Args:
        query: Gmail search query (e.g. 'from:alex@example.com newer_than:30d').
        account: Account short name or email (defaults to the primary/draft account).
        limit: Max messages to return (1-10; kept compact so results stay inline).
    """
    try:
        cfg, _ = _get_cfg_and_store()
        acc = _resolve_email_account(cfg, account)
        results = search_account_mail(acc, cfg, query, limit=max(1, min(limit, 10)))
        for r in results:
            if isinstance(r.get("snippet"), str):
                r["snippet"] = r["snippet"][:220]
        return _to_json({"account": acc.email, "count": len(results), "messages": results})
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def get_email_thread(
    thread_id_hex: str,
    account: str = "",
    max_messages: int = 6,
) -> str:
    """Fetch recent messages in a Gmail thread read-only (BODY.PEEK[]) for deep context & research.

    Args:
        thread_id_hex: Hexadecimal (or decimal) Gmail X-GM-THRID.
        account: Account short name or email (defaults to the primary/draft account).
        max_messages: Max recent messages in the thread to return (1-10).
    """
    try:
        cfg, _ = _get_cfg_and_store()
        acc = _resolve_email_account(cfg, account)
        thread = get_thread_messages(acc, cfg, thread_id_hex, max_messages=max(1, min(max_messages, 10)))
        for msg in thread.get("messages", []):
            if isinstance(msg.get("body_text"), str) and len(msg["body_text"]) > 3500:
                msg["body_text"] = msg["body_text"][:3500] + "\n...[truncated]..."
            if isinstance(msg.get("pdf_attachments_text"), str) and len(msg["pdf_attachments_text"]) > 5000:
                msg["pdf_attachments_text"] = msg["pdf_attachments_text"][:5000] + "\n...[truncated]..."
            if isinstance(msg.get("snippet"), str):
                msg["snippet"] = msg["snippet"][:220]
        return _to_json(thread)
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def stage_gmail_draft(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    in_reply_to: str = "",
    references: str = "",
    thread_id_hex: str = "",
    account: str = "",
) -> str:
    """Stage a threaded reply draft inside Gmail's Drafts folder. NEVER sends email.

    Args:
        to: Recipient email address(es).
        subject: Email subject line ('Re: ' is prepended if missing).
        body: Plain-text email body calibrated to the recipient.
        cc: Optional CC address(es).
        in_reply_to: Parent Message-ID for Gmail thread continuity.
        references: Space-separated ancestor Message-IDs for threading.
        thread_id_hex: Hex Gmail thread ID so the returned clickable link points directly to the thread.
        account: Account to stage the draft in (defaults to configured draft_account).
    """
    try:
        cfg, _ = _get_cfg_and_store()
        acc = _resolve_email_account(cfg, account or cfg.default_draft_account())
        result = stage_reply_draft(
            acc,
            cfg,
            to_addrs=to,
            cc_addrs=cc,
            subject=subject,
            body_text=body,
            in_reply_to=in_reply_to,
            references=references,
            thread_id_hex=thread_id_hex,
        )
        return _to_json(result)
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def search_drive_files(query: str, limit: int = 15) -> str:
    """Search Google Drive read-only by filename or full-text content."""
    try:
        cfg, _ = _get_cfg_and_store()
        files = _search_drive_files(cfg, query, limit=max(1, min(limit, 30)))
        return _to_json({"count": len(files), "files": files})
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def get_drive_file_content(file_id: str, max_chars: int = 16000) -> str:
    """Export and read text content of a Google Doc, Sheet (CSV), Slides deck, PDF (with OCR fallback), or text file (read-only)."""
    try:
        cfg, _ = _get_cfg_and_store()
        data = _get_drive_file_content(cfg, file_id, max_chars=max(500, min(max_chars, 40000)))
        return _to_json(data)
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def list_drive_comments(file_id: str, include_resolved: bool = False) -> str:
    """List Google Drive comments and replies on a document (read-only)."""
    try:
        cfg, _ = _get_cfg_and_store()
        comments = _list_drive_comments(cfg, file_id, include_resolved=include_resolved)
        return _to_json({"file_id": file_id, "count": len(comments), "comments": comments})
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def list_upcoming_events(lookahead_hours: int = 48) -> str:
    """List upcoming Google Calendar events across primary and configured/subscribed calendars within the lookahead window (read-only)."""
    try:
        cfg, _ = _get_cfg_and_store()
        events = scan_upcoming_calendar_events(cfg, lookahead_hours=max(1, min(lookahead_hours, 168)))
        return _to_json({"count": len(events), "events": [e.model_dump() for e in events]})
    except Exception as exc:
        return _to_json({"error": f"{type(exc).__name__}: {exc}"})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
