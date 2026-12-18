"""Deterministic zero-LLM filters and priority heuristics for Email, Drive, and Calendar."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import getaddresses
from zoneinfo import ZoneInfo

from proactive_assistant.config import AppConfig
from proactive_assistant.models import (
    ActionItem,
    CalendarPrepItem,
    DriveActivityItem,
    EmailThreadSnapshot,
    LocalFileItem,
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
CALENDAR_RSVP_SUBJECT_RE = re.compile(
    r"^(invitation|updated invitation|accepted|declined|tentative|canceled event|cancelled event)\s*:",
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
    muted_senders: set[str] | None = None,
) -> FilterDecision:
    """Decide whether an email thread warrants deep research & draft preparation."""
    msg = thread.latest_message
    sender_email = msg.sender_email.strip().lower()
    own_emails = cfg.user_identity.own_emails_lower()

    # 0. Never collide with or overwrite an existing draft on this thread
    if (
        cfg.email.skip_if_draft_exists
        and existing_draft_thread_ids
        and thread.thread_id_hex.lower() in existing_draft_thread_ids
    ):
        return FilterDecision(keep=False, reason="existing_draft_present")

    # 0b. Skip senders reversibly muted via the self-tuning feedback loop
    if muted_senders and sender_email in muted_senders:
        return FilterDecision(keep=False, reason=f"feedback_muted_sender:{sender_email}")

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

    # 3. Skip ignored senders, domains, and regex patterns (personal bot reports / muted senders)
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
    if CALENDAR_RSVP_SUBJECT_RE.search(thread.subject.strip()):
        return FilterDecision(keep=False, reason="calendar_rsvp_or_invite")

    for rx in cfg.email.ignore_subject_patterns:
        if re.search(rx, thread.subject, re.IGNORECASE):
            return FilterDecision(keep=False, reason=f"ignore_subject_regex:{rx}")

    # 4. Skip short-lived OTP / security codes & routine marketing/receipts
    if OTP_SUBJECT_RE.search(thread.subject):
        return FilterDecision(keep=False, reason="otp_or_security_code")
    if BULK_SUBJECT_RE.search(thread.subject) and not QUESTION_RE.search(msg.body_text[:600]):
        return FilterDecision(keep=False, reason="bulk_or_receipt_subject")

    # 5. Compute priority & recommended action
    combined = f"{thread.subject}\n{msg.body_text[:1500]}\n{msg.pdf_attachments_text[:1000]}"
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
        "Inspect the full email thread and any referenced quotes, PDFs, or Google Drive documents, "
        "perform supporting web research if facts/specs/options are needed, and stage a natural "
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
            "draft_account": cfg.default_draft_account(),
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
            "pdf_attachments_text": msg.pdf_attachments_text[:3000],
            "pdf_attachments_ocr": msg.pdf_attachments_ocr,
            "snippet": msg.snippet[:500],
            "body_preview": msg.body_text[:3000],
        },
    )
    return FilterDecision(keep=True, reason="actionable_human_email", item=item)


def evaluate_waiting_sent_thread(
    thread: EmailThreadSnapshot,
    cfg: AppConfig,
    *,
    existing_draft_thread_ids: set[str] | None = None,
) -> FilterDecision:
    """Evaluate a sent email thread where the counterparty has not replied within waiting_min_days."""
    msg = thread.latest_message
    own_emails = cfg.user_identity.own_emails_lower()
    own_emails.add(thread.account_email.strip().lower())

    if (
        cfg.email.skip_if_draft_exists
        and existing_draft_thread_ids
        and thread.thread_id_hex.lower() in existing_draft_thread_ids
    ):
        return FilterDecision(keep=False, reason="existing_draft_present")

    # Verify latest message in thread is truly from self
    if msg.sender_email.strip().lower() not in own_emails:
        return FilterDecision(keep=False, reason="counterparty_already_replied")

    # Extract external recipients from To/Cc (skip notes-to-self & noreply recipients)
    recipients = [
        addr.strip().lower()
        for _, addr in getaddresses([msg.to, msg.cc])
        if addr and addr.strip().lower() not in own_emails
    ]
    if not recipients:
        return FilterDecision(keep=False, reason="self_only_sent_note")

    for rec in recipients:
        if any(pat.lower() in rec for pat in cfg.email.ignored_senders):
            return FilterDecision(keep=False, reason=f"ignored_recipient:{rec}")
        rec_dom = rec.split("@", 1)[1] if "@" in rec else ""
        if any(dom.lower() in rec_dom for dom in cfg.email.ignored_domains):
            return FilterDecision(keep=False, reason=f"ignored_recipient_domain:{rec_dom}")
        if any(re.search(rx, rec, re.IGNORECASE) for rx in cfg.email.ignore_sender_patterns):
            return FilterDecision(keep=False, reason="ignore_recipient_regex")

    if CALENDAR_RSVP_SUBJECT_RE.search(thread.subject.strip()):
        return FilterDecision(keep=False, reason="calendar_rsvp_or_invite")

    for rx in cfg.email.ignore_subject_patterns:
        if re.search(rx, thread.subject, re.IGNORECASE):
            return FilterDecision(keep=False, reason=f"ignore_subject_regex:{rx}")

    days_since_sent = cfg.email.waiting_min_days
    if msg.date_iso:
        try:
            sent_dt = datetime.fromisoformat(msg.date_iso)
            if sent_dt.tzinfo is None:
                sent_dt = sent_dt.replace(tzinfo=UTC)
            days_since_sent = max(0, int((datetime.now(UTC) - sent_dt.astimezone(UTC)).total_seconds() // 86400))
            if days_since_sent < cfg.email.waiting_min_days:
                return FilterDecision(keep=False, reason="sent_too_recently")
        except ValueError:
            pass

    # Stable fingerprint per sent message so we only nudge once per unanswered sent email
    fingerprint = _sha256_short("waiting", thread.thread_id_hex, msg.message_id or msg.uid)
    to_preview = ", ".join(recipients[:3])

    item = ActionItem(
        source=SourceKind.EMAIL,
        account=thread.account_email,
        external_id=thread.thread_id_hex,
        fingerprint=fingerprint,
        title=f"[Follow-Up?] {thread.subject[:85] or '(No subject)'}",
        summary=(
            f"No reply after ~{days_since_sent}d since your email to {to_preview} — "
            f"{msg.snippet[:180].strip() or '(empty preview)'}"
        ),
        priority=Priority.MEDIUM,
        recommended_action=(
            "Inspect the full email thread to confirm whether the counterparty still owes a reply, "
            "deliverable, quote, or confirmation. If so, stage a brief, low-pressure follow-up nudge "
            "draft on the same Gmail thread (never auto-send)."
        ),
        url=thread.gmail_url,
        context={
            "followup_mode": True,
            "days_since_sent": days_since_sent,
            "account_name": thread.account_name,
            "account_email": thread.account_email,
            "draft_account": cfg.default_draft_account(),
            "thread_id_dec": thread.thread_id_dec,
            "thread_id_hex": thread.thread_id_hex,
            "latest_uid": msg.uid,
            "latest_message_id": msg.message_id,
            "sender": msg.sender,
            "sender_email": recipients[0],
            "recipients": recipients,
            "to": msg.to,
            "cc": msg.cc,
            "subject": thread.subject,
            "date_iso": msg.date_iso,
            "message_count": thread.message_count,
            "snippet": msg.snippet[:500],
            "body_preview": msg.body_text[:2500],
        },
    )
    return FilterDecision(keep=True, reason="waiting_on_counterparty_reply", item=item)


def evaluate_drive_activity(activity: DriveActivityItem, cfg: AppConfig) -> FilterDecision:
    """Decide whether a Google Drive/Docs/Sheets comment, meeting notes, drop-folder PDF, or edit needs proactive work."""
    own_emails = cfg.user_identity.own_emails_lower()
    aliases = [a.lower() for a in cfg.user_identity.mention_aliases if a.strip()]

    external_comments = [
        c
        for c in activity.unresolved_comments
        if not c.resolved and c.author_email.strip().lower() not in own_emails
    ]
    mentioned_comments = [
        c
        for c in external_comments
        if any(alias in c.content.lower() for alias in aliases)
    ]

    last_mod_email = activity.last_modifying_user_email.strip().lower()
    modified_by_other = bool(last_mod_email and last_mod_email not in own_emails)

    name_lower = activity.name.lower()
    is_meeting_notes = (
        cfg.google_workspace.drive.scan_meeting_notes
        and activity.mime_type == "application/vnd.google-apps.document"
        and any(pat.lower() in name_lower for pat in cfg.google_workspace.drive.meeting_notes_patterns)
    )
    is_drop_folder = activity.trigger_reason == "drop_folder"

    if is_meeting_notes:
        priority = Priority.HIGH
        reason = "meeting_notes_action_extraction"
        title_prefix = "[Meeting Notes]"
        summary = f"Recent meeting notes doc '{activity.name}' updated {activity.modified_time}."
        recommended_action = (
            "Read the meeting notes via get_drive_file_content, extract concrete action items, "
            "commitments, and deadlines assigned to the user, cross-check related Gmail threads, "
            "and stage any follow-up reply drafts needed (never auto-send)."
        )
    elif is_drop_folder:
        priority = Priority.HIGH
        reason = "drive_drop_folder_document"
        title_prefix = "[Drive Inbox]"
        summary = (
            f"Document '{activity.name}' added to Drive Proactive Inbox"
            + (" (OCR extracted)" if activity.used_ocr else "")
            + "."
        )
        recommended_action = (
            "Inspect the full document via get_drive_file_content (supports Google Docs, Sheets, "
            "and PDF/OCR), extract key figures, clauses, and deadlines, cross-check related Gmail "
            "threads, and stage any follow-up questions or reply drafts."
        )
    elif mentioned_comments:
        priority = Priority.HIGH
        reason = "direct_mention_in_unresolved_comment"
        title_prefix = "[Drive]"
        summary = (
            f"{len(mentioned_comments)} unresolved comment(s) mentioning you on "
            f"'{activity.name}' (latest by {mentioned_comments[0].author_name or mentioned_comments[0].author_email})."
        )
        recommended_action = (
            "Read the document and its unresolved comments, research any questions raised, "
            "and prepare a clear suggested response (plus a Gmail reply draft if an email thread exists). "
            "Do not modify shared Drive permissions or post comments without explicit user approval."
        )
    elif external_comments:
        priority = Priority.MEDIUM
        reason = "unresolved_collaborator_comment"
        title_prefix = "[Drive]"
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
        title_prefix = "[Drive]"
        summary = (
            f"Newly shared file '{activity.name}' from "
            f"{activity.last_modifying_user_name or activity.last_modifying_user_email or 'collaborator'}."
        )
        recommended_action = (
            "Inspect the shared file, summarise key takeaways, flag any open questions or deadlines, "
            "and draft a response if follow-up is implied."
        )
    elif modified_by_other:
        priority = Priority.LOW
        reason = "collaborator_edit"
        title_prefix = "[Drive]"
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
        account=cfg.google_workspace.account_email,
        external_id=activity.file_id,
        fingerprint=fingerprint,
        title=f"{title_prefix} {activity.name[:85]}",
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
            "extracted_text_preview": activity.extracted_text[:3000],
            "used_ocr": activity.used_ocr,
        },
    )
    return FilterDecision(keep=True, reason=reason, item=item)


def evaluate_local_file(local_file: LocalFileItem, cfg: AppConfig) -> FilterDecision:
    """Evaluate a recently added PDF/text file in an opt-in local drop folder."""
    fingerprint = _sha256_short(local_file.path, str(local_file.size_bytes), local_file.modified_iso)
    snippet = " ".join(local_file.content_preview.split())[:220] or "(no extractable text)"
    item = ActionItem(
        source=SourceKind.LOCAL_FILE,
        account="local",
        external_id=local_file.path,
        fingerprint=fingerprint,
        title=f"[Inbox PDF] {local_file.name[:85]}",
        summary=f"{local_file.name} ({local_file.size_bytes // 1024} KB) — {snippet}",
        priority=Priority.MEDIUM,
        recommended_action=(
            "Review the extracted document content stored in item context, identify amounts, "
            "deadlines, clauses, or action items, cross-check related Gmail threads, and stage "
            "any needed reply draft or checklist."
        ),
        url=f"file://{local_file.path}",
        context={
            "path": local_file.path,
            "name": local_file.name,
            "size_bytes": local_file.size_bytes,
            "modified_iso": local_file.modified_iso,
            "used_ocr": local_file.used_ocr,
            "extracted_text": local_file.content_preview[:8000],
        },
    )
    return FilterDecision(keep=True, reason="local_drop_folder_file", item=item)


def evaluate_calendar_event(event: CalendarPrepItem, cfg: AppConfig) -> FilterDecision:
    """Decide whether an upcoming calendar event warrants a proactive prep brief."""
    if cfg.google_workspace.calendar.ignore_all_day and event.is_all_day:
        return FilterDecision(keep=False, reason="all_day_event")

    own_emails = cfg.user_identity.own_emails_lower()

    # Check if the user declined the invite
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

    priority = Priority.HIGH if (external_attendees and (event.attachment_urls or event.description.strip())) else Priority.MEDIUM
    fingerprint = _sha256_short(event.event_id, event.start_iso, event.summary)

    attendee_str = ", ".join(
        a.display_name or a.email for a in external_attendees[:6]
    ) or "No external guests"

    item = ActionItem(
        source=SourceKind.CALENDAR,
        account=cfg.google_workspace.account_email,
        external_id=event.event_id,
        fingerprint=fingerprint,
        title=f"[Calendar Prep] {event.summary[:85]}",
        summary=f"Starts {event.start_iso} — {attendee_str}",
        priority=priority,
        recommended_action=(
            "Build a concise pre-meeting prep brief: cross-check recent Gmail threads with the "
            "attendees, inspect any attached or related Google Drive documents, run any needed "
            "background research, and propose key questions/decisions (plus a pre-meeting email draft if helpful)."
        ),
        url=event.html_link,
        context={
            "event_id": event.event_id,
            "calendar_id": event.calendar_id,
            "calendar_name": event.calendar_name,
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
