"""Typed domain models for proactive action items, snapshots, and scan telemetry."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class SourceKind(StrEnum):
    EMAIL = "email"
    DRIVE = "drive"
    CALENDAR = "calendar"
    LOCAL_FILE = "local_file"


class Priority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ItemStatus(StrEnum):
    NEW = "new"
    DISPATCHED = "dispatched"
    DRAFTED = "drafted"
    SNOOZED = "snoozed"
    DONE = "done"
    DISMISSED = "dismissed"
    SKIPPED = "skipped"


class EmailMessageSummary(BaseModel):
    uid: str
    message_id: str
    sender: str
    sender_email: str
    to: str = ""
    cc: str = ""
    subject: str = ""
    date_iso: str = ""
    snippet: str = ""
    body_text: str = ""
    has_list_unsubscribe: bool = False
    auto_submitted: str = ""
    precedence: str = ""
    attachment_names: list[str] = Field(default_factory=list)
    pdf_attachments_text: str = ""
    pdf_attachments_ocr: bool = False
    size_bytes: int = 0


class EmailThreadSnapshot(BaseModel):
    account_name: str
    account_email: str
    thread_id_dec: str
    thread_id_hex: str
    gmail_url: str
    subject: str
    participants: list[str] = Field(default_factory=list)
    latest_message: EmailMessageSummary
    message_count: int = 1
    labels: list[str] = Field(default_factory=list)


class DriveCommentInfo(BaseModel):
    comment_id: str
    author_name: str = ""
    author_email: str = ""
    content: str = ""
    created_time: str = ""
    modified_time: str = ""
    resolved: bool = False
    quoted_text: str = ""
    replies_count: int = 0


class DriveActivityItem(BaseModel):
    file_id: str
    name: str
    mime_type: str
    web_view_link: str = ""
    modified_time: str = ""
    last_modifying_user_name: str = ""
    last_modifying_user_email: str = ""
    shared_with_me_time: str = ""
    owners: list[str] = Field(default_factory=list)
    unresolved_comments: list[DriveCommentInfo] = Field(default_factory=list)
    trigger_reason: str = ""
    extracted_text: str = ""
    used_ocr: bool = False


class LocalFileItem(BaseModel):
    path: str
    name: str
    size_bytes: int
    modified_iso: str
    content_preview: str = ""
    used_ocr: bool = False


class CalendarAttendee(BaseModel):
    email: str = ""
    display_name: str = ""
    response_status: str = ""
    is_self: bool = False
    is_organizer: bool = False


class CalendarPrepItem(BaseModel):
    event_id: str
    calendar_id: str = "primary"
    calendar_name: str = ""
    summary: str
    start_iso: str
    end_iso: str
    html_link: str = ""
    location: str = ""
    description: str = ""
    organizer_email: str = ""
    attendees: list[CalendarAttendee] = Field(default_factory=list)
    attachment_urls: list[str] = Field(default_factory=list)
    is_all_day: bool = False


class ActionItem(BaseModel):
    source: SourceKind
    account: str
    external_id: str
    fingerprint: str
    title: str
    summary: str
    priority: Priority = Priority.MEDIUM
    topic: str = "general"
    recommended_action: str
    url: str = ""
    context: dict[str, Any] = Field(default_factory=dict)
    status: ItemStatus = ItemStatus.NEW
    conversation_id: str | None = None
    draft_ref: str | None = None
    notes: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DispatchResult(BaseModel):
    dispatched: bool
    method: str  # "conversation_service" | "agentapi" | "dry_run" | "skipped" | "error"
    conversation_id: str | None = None
    title: str = ""
    error: str | None = None


class ScanSummary(BaseModel):
    started_at: datetime
    finished_at: datetime
    dry_run: bool
    scanned_counts: dict[str, int] = Field(default_factory=dict)
    new_actionable: int = 0
    dispatched: int = 0
    skipped_dedupe: int = 0
    skipped_filtered: int = 0
    skipped_rate_limit: int = 0
    auto_resolved: int = 0
    deadline_nudges: int = 0
    snoozed_resurfaced: int = 0
    errors: list[str] = Field(default_factory=list)
    dispatched_items: list[dict[str, Any]] = Field(default_factory=list)
