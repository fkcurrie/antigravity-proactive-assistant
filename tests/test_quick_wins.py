"""Tests for v1.2.0 features: waiting-on-reply, meeting notes, multi-calendar, and PDF/drop-folder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from proactive_assistant.config import AppConfig, UserIdentityConfig
from proactive_assistant.connectors.google_workspace import resolve_target_calendars
from proactive_assistant.connectors.local_files import scan_local_drop_folders
from proactive_assistant.filters.heuristics import (
    evaluate_drive_activity,
    evaluate_local_file,
    evaluate_waiting_sent_thread,
)
from proactive_assistant.filters.topics import classify_topic_deterministic
from proactive_assistant.models import (
    DriveActivityItem,
    EmailMessageSummary,
    EmailThreadSnapshot,
    Priority,
)
from proactive_assistant.pdf_extract import extract_pdf_text_from_bytes


def _sample_cfg() -> AppConfig:
    return AppConfig(
        user_identity=UserIdentityConfig(
            name="Alice Example",
            emails=["alice@example.com"],
            mention_aliases=["Alice", "Alice Example", "alice@example.com"],
        )
    )


def _sent_thread(
    *,
    sender_email: str = "alice@example.com",
    to: str = "Bob Vendor <bob@vendor.example>",
    subject: str = "Project proposal estimate follow-up",
    days_ago: int = 5,
    body: str = "Hi Bob, could you send over the revised project proposal and estimate?",
) -> EmailThreadSnapshot:
    sent_iso = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    return EmailThreadSnapshot(
        account_name="primary",
        account_email="alice@example.com",
        thread_id_dec="555000",
        thread_id_hex="87808",
        gmail_url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/87808",
        subject=subject,
        participants=[sender_email],
        latest_message=EmailMessageSummary(
            uid="77",
            message_id="<sent-77@example.com>",
            sender=f"Alice Example <{sender_email}>",
            sender_email=sender_email,
            to=to,
            subject=subject,
            date_iso=sent_iso,
            snippet=body[:120],
            body_text=body,
        ),
    )


def test_waiting_sent_thread_filters_and_keeps_unanswered_requests() -> None:
    cfg = _sample_cfg()

    # Too recent (< 3 days) -> skip
    assert evaluate_waiting_sent_thread(_sent_thread(days_ago=1), cfg).keep is False
    # Counterparty already replied -> skip
    assert evaluate_waiting_sent_thread(_sent_thread(sender_email="bob@vendor.example"), cfg).keep is False
    # Note to self -> skip
    assert evaluate_waiting_sent_thread(_sent_thread(to="alice@example.com"), cfg).keep is False
    # Noreply recipient -> skip
    assert evaluate_waiting_sent_thread(_sent_thread(to="no-reply@vendor.example"), cfg).keep is False
    # Outbound Google Calendar invite / RSVP emails -> skip in Stage 1
    assert (
        evaluate_waiting_sent_thread(
            _sent_thread(subject="Declined: Weekly Sync @ Fri Dec 25, 2026"), cfg
        ).keep
        is False
    )
    assert (
        evaluate_waiting_sent_thread(
            _sent_thread(subject="Invitation: Dentist @ Tue Dec 22, 2026"), cfg
        ).keep
        is False
    )
    # Existing draft on thread -> skip
    assert (
        evaluate_waiting_sent_thread(_sent_thread(), cfg, existing_draft_thread_ids={"87808"}).keep
        is False
    )

    kept = evaluate_waiting_sent_thread(_sent_thread(days_ago=5), cfg)
    assert kept.keep is True
    assert kept.item is not None
    assert kept.item.context["followup_mode"] is True
    assert kept.item.title.startswith("[Follow-Up?]")
    assert classify_topic_deterministic(kept.item, cfg) == "work-projects"


def test_drive_meeting_notes_and_drop_folder_override_self_edit_skip() -> None:
    cfg = _sample_cfg()

    # Google Meet / Gemini notes doc owned/edited by self should STILL be kept
    notes = DriveActivityItem(
        file_id="meet-1",
        name="Q1 Architecture Sync - Notes by Gemini",
        mime_type="application/vnd.google-apps.document",
        web_view_link="https://docs.google.com/document/d/meet-1/edit",
        modified_time="2026-12-17T20:00:00Z",
        last_modifying_user_email="alice@example.com",
        trigger_reason="modified",
    )
    res_notes = evaluate_drive_activity(notes, cfg)
    assert res_notes.keep is True
    assert res_notes.item is not None
    assert res_notes.item.priority == Priority.HIGH
    assert res_notes.item.title.startswith("[Meeting Notes]")
    assert res_notes.item.context["trigger_reason"] == "meeting_notes_action_extraction"

    # Self-uploaded PDF inside Drive Proactive Inbox drop folder should be kept with preview
    drop_pdf = DriveActivityItem(
        file_id="pdf-1",
        name="Acme_Invoice_250168.pdf",
        mime_type="application/pdf",
        web_view_link="https://drive.google.com/file/d/pdf-1/view",
        modified_time="2026-12-17T20:10:00Z",
        last_modifying_user_email="alice@example.com",
        trigger_reason="drop_folder",
        extracted_text="Invoice 250168 for annual billing statement. Total payment due: $1,850.00.",
    )
    res_drop = evaluate_drive_activity(drop_pdf, cfg)
    assert res_drop.keep is True
    assert res_drop.item is not None
    assert res_drop.item.title.startswith("[Drive Inbox]")
    assert classify_topic_deterministic(res_drop.item, cfg) == "finance-bills"


def test_multi_calendar_discovery_skips_holidays_and_keeps_shared() -> None:
    cfg = _sample_cfg()

    class _FakeCalList:
        def execute(self) -> dict[str, Any]:
            return {
                "items": [
                    {"id": "alice@example.com", "summary": "alice@example.com", "primary": True, "selected": True},
                    {"id": "family@group.calendar.google.com", "summary": "Family & School", "selected": True},
                    {
                        "id": "en.usa#holiday@group.v.calendar.google.com",
                        "summary": "Holidays in United States",
                        "selected": True,
                    },
                    {
                        "id": "addressbook#contacts@group.v.calendar.google.com",
                        "summary": "Birthdays",
                        "selected": True,
                    },
                    {"id": "hidden@group.calendar.google.com", "summary": "Hidden", "selected": False},
                ]
            }

    class _FakeService:
        def calendarList(self) -> Any:
            class _Wrap:
                def list(self, **_kwargs: Any) -> _FakeCalList:
                    return _FakeCalList()

            return _Wrap()

    resolved = dict(resolve_target_calendars(_FakeService(), cfg))
    assert "alice@example.com" in resolved
    assert "family@group.calendar.google.com" in resolved
    assert "en.usa#holiday@group.v.calendar.google.com" not in resolved
    assert "addressbook#contacts@group.v.calendar.google.com" not in resolved
    assert "hidden@group.calendar.google.com" not in resolved


def test_local_drop_folder_and_pdf_extraction(tmp_path: Path) -> None:
    minimal_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length 74 >> stream\n"
        b"BT /F1 12 Tf 72 720 Td (Invoice 9912 for Home Insurance policy claim payment due Jan 15.) Tj ET\n"
        b"endstream endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000365 00000 n \n"
        b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n435\n%%EOF\n"
    )
    text, used_ocr = extract_pdf_text_from_bytes(minimal_pdf, enable_ocr=False)
    assert "Home Insurance" in text
    assert used_ocr is False

    inbox = tmp_path / "Proactive-Inbox"
    inbox.mkdir()
    pdf_file = inbox / "Policy_Notice.pdf"
    pdf_file.write_bytes(minimal_pdf)

    cfg = _sample_cfg()
    cfg.local_drop.enabled = True
    cfg.local_drop.watch_dirs = [str(inbox)]

    found = scan_local_drop_folders(cfg)
    assert len(found) == 1
    assert "Home Insurance" in found[0].content_preview

    dec = evaluate_local_file(found[0], cfg)
    assert dec.keep is True
    assert dec.item is not None
    assert classify_topic_deterministic(dec.item, cfg) == "home-personal"
