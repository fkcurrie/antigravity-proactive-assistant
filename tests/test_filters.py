"""Tests for deterministic zero-LLM heuristics across Email, Drive, Calendar, and quiet hours."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from proactive_assistant.config import AppConfig, EmailAccountConfig, UserIdentityConfig
from proactive_assistant.filters.heuristics import (
    evaluate_calendar_event,
    evaluate_drive_activity,
    evaluate_email_thread,
    is_within_quiet_hours,
)
from proactive_assistant.models import (
    CalendarAttendee,
    CalendarPrepItem,
    DriveActivityItem,
    DriveCommentInfo,
    EmailMessageSummary,
    EmailThreadSnapshot,
    Priority,
)


def _cfg() -> AppConfig:
    cfg = AppConfig(
        timezone="America/New_York",
        user_identity=UserIdentityConfig(
            name="Alice Example",
            emails=["alice@example.com"],
            mention_aliases=["Alice", "Alice Example", "alice@example.com"],
        ),
    )
    cfg.email.accounts = [
        EmailAccountConfig(
            name="primary",
            email="alice@example.com",
            password_env="PROACTIVE_IMAP_PASSWORD_PRIMARY",
        )
    ]
    cfg.email.ignore_subject_patterns = [r"^\[DAILY BOT REPORT\]"]
    cfg.email.ignore_sender_patterns = [r"^alerts@noisy-saas\.example$"]
    cfg.google_workspace.account_email = "alice@example.com"
    return cfg


def _thread(
    *,
    sender_email: str = "bob@vendor.example",
    subject: str = "Project schedule confirmation",
    body: str = "Hi Alice, can you please confirm the delivery window by Friday?",
    has_list_unsubscribe: bool = False,
    auto_submitted: str = "",
) -> EmailThreadSnapshot:
    return EmailThreadSnapshot(
        account_name="primary",
        account_email="alice@example.com",
        thread_id_dec="123456",
        thread_id_hex="1e240",
        gmail_url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/1e240",
        subject=subject,
        participants=[sender_email],
        latest_message=EmailMessageSummary(
            uid="42",
            message_id="<msg42@vendor.example>",
            sender=f"Bob <{sender_email}>",
            sender_email=sender_email,
            subject=subject,
            date_iso="2026-12-17T18:00:00-05:00",
            snippet=body[:120],
            body_text=body,
            has_list_unsubscribe=has_list_unsubscribe,
            auto_submitted=auto_submitted,
        ),
    )


def test_email_filters_noise_regexes_and_existing_drafts() -> None:
    cfg = _cfg()

    assert evaluate_email_thread(_thread(sender_email="alice@example.com"), cfg).keep is False
    assert evaluate_email_thread(_thread(has_list_unsubscribe=True), cfg).keep is False
    assert evaluate_email_thread(_thread(auto_submitted="auto-generated"), cfg).keep is False
    assert evaluate_email_thread(_thread(sender_email="no-reply@service.example"), cfg).keep is False
    assert evaluate_email_thread(_thread(subject="Your one-time verification code"), cfg).keep is False
    assert evaluate_email_thread(_thread(subject="[DAILY BOT REPORT] Nightly summary"), cfg).keep is False
    assert evaluate_email_thread(_thread(sender_email="alerts@noisy-saas.example"), cfg).keep is False
    assert evaluate_email_thread(_thread(), cfg, existing_draft_thread_ids={"1e240"}).keep is False

    kept = evaluate_email_thread(_thread(), cfg)
    assert kept.keep is True
    assert kept.item is not None
    assert kept.item.priority == Priority.HIGH


def test_drive_activity_filters_and_prioritises_mentions() -> None:
    cfg = _cfg()

    self_only = DriveActivityItem(
        file_id="doc-1",
        name="Personal Notes",
        mime_type="application/vnd.google-apps.document",
        modified_time="2026-12-17T20:00:00Z",
        last_modifying_user_email="alice@example.com",
    )
    assert evaluate_drive_activity(self_only, cfg).keep is False

    mentioned = DriveActivityItem(
        file_id="doc-2",
        name="Q1 Budget Sheet",
        mime_type="application/vnd.google-apps.spreadsheet",
        web_view_link="https://docs.google.com/spreadsheets/d/doc-2/edit",
        modified_time="2026-12-17T20:05:00Z",
        last_modifying_user_name="Carol",
        last_modifying_user_email="carol@studio.example",
        unresolved_comments=[
            DriveCommentInfo(
                comment_id="c1",
                author_name="Carol",
                author_email="carol@studio.example",
                content="@Alice can you verify line 14?",
                modified_time="2026-12-17T20:05:00Z",
            )
        ],
    )
    res = evaluate_drive_activity(mentioned, cfg)
    assert res.keep is True
    assert res.item is not None
    assert res.item.priority == Priority.HIGH


def test_calendar_filters_and_keeps_external_meetings() -> None:
    cfg = _cfg()

    all_day = CalendarPrepItem(
        event_id="ev-1",
        summary="Public Holiday",
        start_iso="2026-12-25",
        end_iso="2026-12-26",
        is_all_day=True,
    )
    assert evaluate_calendar_event(all_day, cfg).keep is False

    solo = CalendarPrepItem(
        event_id="ev-2",
        summary="Focus Block",
        start_iso="2026-12-18T08:00:00-05:00",
        end_iso="2026-12-18T09:00:00-05:00",
    )
    assert evaluate_calendar_event(solo, cfg).keep is False

    declined = CalendarPrepItem(
        event_id="ev-3",
        summary="Optional Sync",
        start_iso="2026-12-18T11:00:00-05:00",
        end_iso="2026-12-18T11:30:00-05:00",
        attendees=[
            CalendarAttendee(email="alice@example.com", is_self=True, response_status="declined"),
            CalendarAttendee(email="bob@vendor.example", response_status="accepted"),
        ],
    )
    assert evaluate_calendar_event(declined, cfg).keep is False

    meeting = CalendarPrepItem(
        event_id="ev-4",
        summary="Vendor Design Sign-off",
        start_iso="2026-12-18T14:00:00-05:00",
        end_iso="2026-12-18T15:00:00-05:00",
        description="Review final quote and milestone schedule.",
        attendees=[
            CalendarAttendee(email="alice@example.com", is_self=True, response_status="accepted"),
            CalendarAttendee(email="carol@studio.example", display_name="Carol", response_status="accepted"),
        ],
    )
    res = evaluate_calendar_event(meeting, cfg)
    assert res.keep is True
    assert res.item is not None
    assert res.item.priority == Priority.HIGH


def test_quiet_hours_overnight_window() -> None:
    cfg = _cfg()
    tz = ZoneInfo("America/New_York")
    assert is_within_quiet_hours(cfg, datetime(2026, 12, 17, 23, 30, tzinfo=tz)) is True
    assert is_within_quiet_hours(cfg, datetime(2026, 12, 18, 3, 15, tzinfo=tz)) is True
    assert is_within_quiet_hours(cfg, datetime(2026, 12, 18, 9, 0, tzinfo=tz)) is False
