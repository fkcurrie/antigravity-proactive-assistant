"""Deterministic zero-LLM filters and priority heuristics for Email, Drive, and Calendar."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from proactive_assistant.config import AppConfig
from proactive_assistant.models import (
    ActionItem,
    CalendarPrepItem,
    DriveActivityItem,
    EmailThreadSnapshot,
    Priority,
    SourceKind,
)

OTP_SUBJECT_RE = re.compile(
    r"\b(verification code|one[- ]time|otp|2fa|sign[- ]in code|security code|login code|reset your password|confirm your email)\b",
    re.IGNORECASE,
)
BULK_SUBJECT_RE = re.compile(
    r"\b(unsubscribe|newsletter|weekly digest|daily digest|promotional|receipt for your|order shipped|your shipment|delivered:|statement is ready)\b",
    re.IGNORECASE,
)
URGENT_RE = re.compile(
    r"\b(urgent|asap|action required|please confirm|deadline|due today|due tomorrow|by friday|by monday|sign|approval needed|time[- ]sensitive|quote expires|valid until)\b",
    re.IGNORECASE,
)
QUESTION_RE = re.compile(
    r"(\?|can you|could you|would you|please let me know|let us know|thoughts\?|confirm|available|follow up|following up|schedule|call|quote|invoice|proposal|review)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FilterDecision:
    keep: bool
    reason: str
    item: ActionItem | None = None


def _sha256_short(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8", errors="replace"))
        h.update(b"\x1f")
    return h.hexdigest()[:24]


def is_within_quiet_hours(cfg: AppConfig, now: datetime | None = None) -> bool:
    """Return True if local wall-clock time falls inside configured quiet hours."""
    start = cfg.scanner.quiet_hours_start
    end = cfg.scanner.quiet_hours_end
    if start is None or end is None:
        return False
    tz = ZoneInfo(cfg.timezone)
    local_hour = (now.astimezone(tz) if now else datetime.now(tz)).hour
    if start < end:
        return start <= local_hour < end
    if start > end:
        return local_hour >= start or local_hour < end
    return False


def evaluate_email_thread(
    thread: EmailThreadSnapshot,
    cfg: AppConfig,
    *,
    existing_draft_thread_ids: set[str] | None = None,
) -> FilterDecision:
    """Decide whether an email thread warrants deep research & draft preparation."""
    msg = thread.latest_message
    sender_email = msg.sender_email.strip().lower()
    own_emails = cfg.user_identity.own_emails_lower()
    own_emails.update(acc.email.strip().lower() for acc in cfg.email.accounts if acc.email.strip())

    # 0. Never collide with or overwrite an existing draft on this thread
    if (
        cfg.email.skip_if_draft_exists
        and existing_draft_thread_ids
        and thread.thread_id_hex.lower() in existing_draft_thread_ids
    ):
        return FilterDecision(keep=False, reason="existing_draft_present")

    # 1. Skip threads where the user already sent the most recent message
    if sender_email in own_emails:
        return FilterDecision(keep=False, reason="latest_message_from_self")

    # 2. Skip automated / bulk / mailing-list / auto-submitted messages
    if msg.auto_submitted and msg.auto_submitted.lower() not in {"no", ""}:
        return FilterDecision(keep=False, reason=f"auto_submitted:{msg.auto_submitted}")
    if msg.precedence and msg.precedence.lower() in {"bulk", "list", "junk", "auto_reply"}:
        return FilterDecision(keep=False, reason=f"precedence:{msg.precedence}")
    if msg.has_list_unsubscribe:
        return FilterDecision(keep=False, reason="has_list_unsubscribe")

    # 3. Skip ignored senders, domains, and regex patterns
    for pattern in cfg.email.ignored_senders:
        if pattern.lower() in sender_email:
            return FilterDecision(keep=False, reason=f"ignored_sender:{pattern}")
    sender_domain = sender_email.split("@", 1)[1] if "@" in sender_email else ""
    for domain in cfg.email.ignored_domains:
        if domain.lower() in sender_domain:
            return FilterDecision(keep=False, reason=f"ignored_domain:{domain}")
    for rx in cfg.email.ignore_sender_patterns:
        if re.search(rx, sender_email, re.IGNORECASE):
            return FilterDecision(keep=False, reason=f"ignore_sender_regex:{rx}")
    for rx in cfg.email.ignore_subject_patterns:
        if re.search(rx, thread.subject, re.IGNORECASE):
            return FilterDecision(keep=False, reason=f"ignore_subject_regex:{rx}")

    # 4. Skip short-lived OTP / security codes & routine marketing/receipts
    if OTP_SUBJECT_RE.search(thread.subject):
        return FilterDecision(keep=False, reason="otp_or_security_code")
    if BULK_SUBJECT_RE.search(thread.subject) and not QUESTION_RE.search(msg.body_text[:600]):
        return FilterDecision(keep=False, reason="bulk_or_receipt_subject")

    # 5. Compute priority & recommended action
    combined = f"{thread.subject}\n{msg.body_text[:1500]}"
    if URGENT_RE.search(combined):
        priority = Priority.HIGH
    elif QUESTION_RE.search(combined) or thread.message_count > 1 or msg.attachment_names:
        priority = Priority.MEDIUM
    else:
        priority = Priority.LOW

    fingerprint = _sha256_short(
        thread.thread_id_hex,
        msg.message_id or msg.uid,
        msg.date_iso,
    )

    action_hint = (
        "Inspect the email thread and any referenced quotes, PDFs, or Google Drive documents, "
        "perform bounded web research if facts/specs/options are needed, and stage a natural "
        "threaded reply draft in Gmail (never auto-send)."
    )

    item = ActionItem(
        source=SourceKind.EMAIL,
        account=thread.account_email,
        external_id=thread.thread_id_hex,
        fingerprint=fingerprint,
        title=f"[Email] {thread.subject[:90] or '(No subject)'}",
        summary=(
            f"From {msg.sender} ({thread.account_email}) — "
            f"{msg.snippet[:220].strip() or '(empty preview)'}"
        ),
        priority=priority,
        recommended_action=action_hint,
        url=thread.gmail_url,
        context={
            "account_name": thread.account_name,
            "account_email": thread.account_email,
            "draft_account": cfg.default_draft_account() or thread.account_email,
            "thread_id_dec": thread.thread_id_dec,
            "thread_id_hex": thread.thread_id_hex,
            "latest_uid": msg.uid,
            "latest_message_id": msg.message_id,
            "sender": msg.sender,
            "sender_email": msg.sender_email,
            "to": msg.to,
            "cc": msg.cc,
            "subject": thread.subject,
            "date_iso": msg.date_iso,
            "message_count": thread.message_count,
            "attachment_names": msg.attachment_names,
            "snippet": msg.snippet[:500],
            "body_preview": msg.body_text[:3000],
        },
    )
    return FilterDecision(keep=True, reason="actionable_human_email", item=item)


def evaluate_drive_activity(activity: DriveActivityItem, cfg: AppConfig) -> FilterDecision:
    """Decide whether a Google Drive/Docs/Sheets comment or edit needs proactive work."""
    own_emails = cfg.user_identity.own_emails_lower()
    if cfg.google_workspace.account_email:
        own_emails.add(cfg.google_workspace.account_email.strip().lower())
    aliases = [a.lower() for a in cfg.user_identity.mention_aliases if a.strip()]
    if cfg.user_identity.name.strip():
        aliases.append(cfg.user_identity.name.strip().lower())
    aliases.extend(own_emails)

    external_comments = [
        c
        for c in activity.unresolved_comments
        if not c.resolved and c.author_email.strip().lower() not in own_emails
    ]
    mentioned_comments = [
        c
        for c in external_comments
        if any(alias in c.content.lower() for alias in aliases if alias)
    ]

    last_mod_email = activity.last_modifying_user_email.strip().lower()
    modified_by_other = bool(last_mod_email and last_mod_email not in own_emails)

    if mentioned_comments:
        priority = Priority.HIGH
        reason = "direct_mention_in_unresolved_comment"
        summary = (
            f"{len(mentioned_comments)} unresolved comment(s) mentioning you on "
            f"'{activity.name}' (latest by {mentioned_comments[0].author_name or mentioned_comments[0].author_email})."
        )
        recommended_action = (
            "Read the document and its unresolved comments, research any questions raised, "
            "and prepare clear suggested responses (plus a Gmail reply draft if an email thread exists). "
            "Do not modify shared Drive permissions or post comments without user approval."
        )
    elif external_comments:
        priority = Priority.MEDIUM
        reason = "unresolved_collaborator_comment"
        summary = (
            f"{len(external_comments)} unresolved collaborator comment(s) on '{activity.name}'."
        )
        recommended_action = (
            "Review the document context and collaborator comment(s), perform any needed research, "
            "and draft proposed replies/edits for the user to review."
        )
    elif activity.trigger_reason == "shared_with_me" and modified_by_other:
        priority = Priority.MEDIUM
        reason = "newly_shared_document"
        summary = (
            f"Newly shared file '{activity.name}' from "
            f"{activity.last_modifying_user_name or activity.last_modifying_user_email or 'collaborator'}."
        )
        recommended_action = (
            "Inspect the shared file, summarise key takeaways, flag open questions or deadlines, "
            "and draft a response if follow-up is implied."
        )
    elif modified_by_other:
        priority = Priority.LOW
        reason = "collaborator_edit"
        summary = (
            f"Collaborator {activity.last_modifying_user_name or last_mod_email} updated '{activity.name}'."
        )
        recommended_action = (
            "Inspect the recent changes in the document and check whether any follow-up action, "
            "research, or reply is needed."
        )
    else:
        return FilterDecision(keep=False, reason="self_only_drive_activity")

    comment_sig = "|".join(
        f"{c.comment_id}:{c.modified_time}" for c in sorted(external_comments, key=lambda x: x.comment_id)
    )
    fingerprint = _sha256_short(activity.file_id, activity.modified_time, comment_sig, reason)

    item = ActionItem(
        source=SourceKind.DRIVE,
        account=cfg.google_workspace.account_email or "google_workspace",
        external_id=activity.file_id,
        fingerprint=fingerprint,
        title=f"[Drive] {activity.name[:90]}",
        summary=summary,
        priority=priority,
        recommended_action=recommended_action,
        url=activity.web_view_link,
        context={
            "file_id": activity.file_id,
            "name": activity.name,
            "mime_type": activity.mime_type,
            "modified_time": activity.modified_time,
            "last_modifying_user_name": activity.last_modifying_user_name,
            "last_modifying_user_email": activity.last_modifying_user_email,
            "trigger_reason": reason,
            "unresolved_comments": [c.model_dump() for c in external_comments[:10]],
        },
    )
    return FilterDecision(keep=True, reason=reason, item=item)


def evaluate_calendar_event(event: CalendarPrepItem, cfg: AppConfig) -> FilterDecision:
    """Decide whether an upcoming calendar event warrants a proactive prep brief."""
    if cfg.google_workspace.calendar.ignore_all_day and event.is_all_day:
        return FilterDecision(keep=False, reason="all_day_event")

    own_emails = cfg.user_identity.own_emails_lower()
    if cfg.google_workspace.account_email:
        own_emails.add(cfg.google_workspace.account_email.strip().lower())

    for att in event.attendees:
        if (att.is_self or att.email.lower() in own_emails) and att.response_status == "declined":
            return FilterDecision(keep=False, reason="declined_event")

    external_attendees = [
        att
        for att in event.attendees
        if not att.is_self
        and att.email
        and att.email.lower() not in own_emails
        and not att.email.lower().endswith("resource.calendar.google.com")
    ]
    has_agenda = bool(event.description.strip() or event.attachment_urls)

    if cfg.google_workspace.calendar.require_external_or_agenda and not (external_attendees or has_agenda):
        return FilterDecision(keep=False, reason="solo_event_without_agenda")

    priority = (
        Priority.HIGH
        if (external_attendees and (event.attachment_urls or event.description.strip()))
        else Priority.MEDIUM
    )
    fingerprint = _sha256_short(event.event_id, event.start_iso, event.summary)

    attendee_str = ", ".join(
        a.display_name or a.email for a in external_attendees[:6]
    ) or "No external guests"

    item = ActionItem(
        source=SourceKind.CALENDAR,
        account=cfg.google_workspace.account_email or "google_workspace",
        external_id=event.event_id,
        fingerprint=fingerprint,
        title=f"[Calendar Prep] {event.summary[:85]}",
        summary=f"Starts {event.start_iso} — {attendee_str}",
        priority=priority,
        recommended_action=(
            "Build a concise pre-meeting prep brief: cross-check recent email threads with the "
            "attendees, inspect attached or related Google Drive documents, run bounded "
            "background research, and propose key questions/decisions."
        ),
        url=event.html_link,
        context={
            "event_id": event.event_id,
            "calendar_id": event.calendar_id,
            "summary": event.summary,
            "start_iso": event.start_iso,
            "end_iso": event.end_iso,
            "location": event.location,
            "organizer_email": event.organizer_email,
            "attendees": [a.model_dump() for a in event.attendees],
            "attachment_urls": event.attachment_urls,
            "description": event.description[:3000],
        },
    )
    return FilterDecision(keep=True, reason="upcoming_event_prep", item=item)
