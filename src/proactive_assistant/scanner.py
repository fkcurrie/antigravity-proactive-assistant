"""Main scan orchestrator across Gmail IMAP, Google Drive/Docs, and Google Calendar."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from proactive_assistant.config import AppConfig
from proactive_assistant.connectors.gmail_imap import (
    GmailConfigError,
    check_thread_resolutions,
    list_draft_thread_ids,
    scan_account_threads,
    scan_waiting_sent_threads,
)
from proactive_assistant.connectors.google_workspace import (
    WorkspaceAuthError,
    scan_drive_activity,
    scan_upcoming_calendar_events,
)
from proactive_assistant.connectors.local_files import scan_local_drop_folders
from proactive_assistant.dispatcher import (
    archive_conversation_if_available,
    dispatch_action_item,
    dispatch_deadline_nudge,
    dispatch_snooze_resurface,
)
from proactive_assistant.filters.classifier import (
    ActionClassifier,
    GeminiActionClassifier,
    ItemAssessment,
    item_classification_key,
)
from proactive_assistant.filters.heuristics import (
    evaluate_calendar_event,
    evaluate_drive_activity,
    evaluate_email_thread,
    evaluate_local_file,
    evaluate_waiting_sent_thread,
    is_within_quiet_hours,
)
from proactive_assistant.filters.topics import resolve_topic_slug
from proactive_assistant.invoices import extract_invoice_fields
from proactive_assistant.models import ActionItem, ItemStatus, Priority, ScanSummary, SourceKind
from proactive_assistant.payments import (
    PaymentRecord,
    collect_all_payment_confirmations,
    is_invoice_like,
    match_payments_for_invoice,
    payment_match_summary_dict,
)
from proactive_assistant.state import StateStore, priority_rank

log = logging.getLogger("proactive_assistant.scanner")


def _dedupe_cross_account_items(items: list[ActionItem], cfg: AppConfig) -> list[ActionItem]:
    """Collapse forwarded copies of the same email across accounts, preferring draft_account."""
    if not cfg.email.deduplicate_across_accounts:
        return items

    preferred = cfg.default_draft_account().lower()
    email_items: list[ActionItem] = [i for i in items if i.source == SourceKind.EMAIL]
    other_items: list[ActionItem] = [i for i in items if i.source != SourceKind.EMAIL]

    email_items.sort(key=lambda i: (0 if i.account.lower() == preferred else 1, priority_rank(i.priority)))

    seen_msg_ids: set[str] = set()
    kept_emails: list[ActionItem] = []
    for item in email_items:
        msg_id = str(item.context.get("latest_message_id") or "").strip().lower()
        fallback_key = (
            f"{str(item.context.get('sender_email') or '').lower()}|"
            f"{str(item.context.get('subject') or '').strip().lower()}|"
            f"{str(item.context.get('date_iso') or '')[:16]}"
        )
        dedupe_key = msg_id or fallback_key
        if dedupe_key in seen_msg_ids:
            continue
        seen_msg_ids.add(dedupe_key)
        kept_emails.append(item)

    return kept_emails + other_items


def _meets_min_priority(priority: Priority, min_priority_str: str) -> bool:
    try:
        threshold = Priority(min_priority_str.strip().lower())
    except ValueError:
        threshold = Priority.MEDIUM
    return priority_rank(priority) <= priority_rank(threshold)


def _normalize_deadline_iso(raw_iso: str | None, timezone_name: str) -> str | None:
    """Normalise YYYY-MM-DD or ISO-8601 into UTC ISO; return None if invalid or long past."""
    if not raw_iso or not raw_iso.strip():
        return None
    text = raw_iso.strip()
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        tz = UTC
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime.fromisoformat(f"{text}T17:00:00").replace(tzinfo=tz)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
    except ValueError:
        return None
    utc_dt = dt.astimezone(UTC)
    if utc_dt < datetime.now(UTC) - timedelta(hours=48):
        return None
    return utc_dt.isoformat()


def sync_external_resolutions(
    cfg: AppConfig,
    store: StateStore,
    *,
    dry_run: bool = False,
    payments: list[PaymentRecord] | None = None,
) -> tuple[int, list[str]]:
    """Detect emails replied to or invoices paid externally, mark items/deadlines done, and archive chats."""
    if not cfg.scanner.auto_resolve_external_replies or not cfg.email.enabled:
        return 0, []

    active = store.list_active_email_items(limit=100)
    if not active:
        return 0, []

    by_account: dict[str, list[dict[str, Any]]] = {}
    for row in active:
        acc_email = str(row.get("account") or "").lower()
        if acc_email:
            by_account.setdefault(acc_email, []).append(row)

    account_map = {a.email.lower(): a for a in cfg.email.accounts if a.enabled}
    resolved_count = 0
    resolved_ids: set[int] = set()
    errors: list[str] = []

    for acc_email, rows in by_account.items():
        acc = account_map.get(acc_email)
        if acc is None:
            continue
        checks: list[tuple[str, str, bool]] = []
        row_by_thr: dict[str, dict[str, Any]] = {}
        for row in rows:
            ctx = row.get("context") or {}
            thr_hex = str(row.get("external_id") or ctx.get("thread_id_hex") or "").strip().lower()
            if not thr_hex:
                continue
            tracked_uid = str(ctx.get("latest_uid") or "")
            is_followup = bool(ctx.get("followup_mode", False))
            checks.append((thr_hex, tracked_uid, is_followup))
            row_by_thr[thr_hex] = row

        try:
            res_map = check_thread_resolutions(acc, cfg, checks)
        except Exception as exc:
            errors.append(f"auto_resolve[{acc.email}]: {type(exc).__name__}: {exc}")
            continue

        for thr_hex, info in res_map.items():
            row = row_by_thr.get(thr_hex)
            if not row:
                continue
            resolved_count += 1
            resolved_ids.add(int(row["id"]))
            if dry_run:
                continue
            reason = str(info.get("reason") or "external_reply_detected")
            store.update_status(
                int(row["id"]),
                ItemStatus.DONE,
                notes=f"auto_resolved: {reason}",
                record_feedback=cfg.feedback.enabled,
                auto_mute_threshold=cfg.feedback.auto_mute_threshold,
            )
            conv_id = str(row.get("conversation_id") or "")
            if conv_id and cfg.scanner.auto_archive_resolved_conversations:
                archive_conversation_if_available(conv_id)

    # Also check open invoice items against outgoing Interac e-Transfer / bank / PayPal confirmations
    if cfg.email.reconcile_invoice_payments:
        open_invoices = [
            row
            for row in active
            if int(row["id"]) not in resolved_ids
            and not bool((row.get("context") or {}).get("followup_mode", False))
            and is_invoice_like(
                str(row.get("title") or ""),
                f"{(row.get('context') or {}).get('body_preview', '')}\n{(row.get('context') or {}).get('pdf_attachments_text', '')}",
            )
        ]
        if open_invoices:
            if payments is None:
                payments, pay_errs = collect_all_payment_confirmations(
                    cfg, lookback=f"{cfg.email.payment_lookback_days}d"
                )
                errors.extend(pay_errs)
            for row in open_invoices:
                ctx = row.get("context") or {}
                match = match_payments_for_invoice(
                    invoice_date_iso=str(ctx.get("date_iso") or row.get("created_at") or ""),
                    counterparty=f"{ctx.get('sender', '')} {ctx.get('sender_email', '')}",
                    subject=str(ctx.get("subject") or row.get("title") or ""),
                    body_text=f"{ctx.get('body_preview', '')}\n{ctx.get('pdf_attachments_text', '')}",
                    payments=payments,
                )
                if match is None:
                    continue
                resolved_count += 1
                if dry_run:
                    continue
                store.update_status(
                    int(row["id"]),
                    ItemStatus.DONE,
                    notes=f"auto_resolved_payment: {match.reason}",
                    record_feedback=cfg.feedback.enabled,
                    auto_mute_threshold=cfg.feedback.auto_mute_threshold,
                )
                store.mark_invoice_by_item_id(int(row["id"]), status="paid", note=match.reason)
                conv_id = str(row.get("conversation_id") or "")
                if conv_id and cfg.scanner.auto_archive_resolved_conversations:
                    archive_conversation_if_available(conv_id)

    return resolved_count, errors


def process_due_deadlines(
    cfg: AppConfig,
    store: StateStore,
    *,
    dry_run: bool = False,
    quiet: bool = False,
) -> tuple[int, list[str]]:
    """Trigger 48h and 24h Antigravity conversation nudges for unresolved approaching deadlines."""
    if not cfg.deadlines.enabled or quiet:
        return 0, []

    now = datetime.now(UTC)
    nudged = 0
    errors: list[str] = []
    windows = sorted({h for h in cfg.deadlines.nudge_hours if h > 0})
    if not windows:
        return 0, []

    for dl in store.list_deadlines(status="open", limit=100):
        try:
            due_dt = datetime.fromisoformat(str(dl["due_iso"]).replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=UTC)
        except ValueError:
            continue

        hours_left = (due_dt - now).total_seconds() / 3600.0
        if hours_left <= 0:
            continue

        trigger_window: int | None = None
        if hours_left <= 24 and 24 in windows and not dl.get("nudged_24h"):
            trigger_window = 24
        elif hours_left <= 48 and 48 in windows and not dl.get("nudged_48h"):
            trigger_window = 48

        if trigger_window is None:
            continue

        res = dispatch_deadline_nudge(dl, trigger_window, cfg, dry_run=dry_run)
        if dry_run:
            nudged += 1
            continue
        if res.dispatched:
            store.mark_deadline_nudged(int(dl["id"]), trigger_window)
            nudged += 1
        elif res.error:
            errors.append(f"deadline[#{dl['id']}]: {res.error}")

    return nudged, errors


def process_due_snoozes(
    cfg: AppConfig,
    store: StateStore,
    *,
    dry_run: bool = False,
    quiet: bool = False,
) -> tuple[int, list[str]]:
    """Resurface snoozed items whose snoozed_until timestamp has arrived."""
    if quiet:
        return 0, []
    due = store.list_due_snoozes(limit=25)
    resurfaced = 0
    errors: list[str] = []
    for row in due:
        res = dispatch_snooze_resurface(row, cfg, dry_run=dry_run)
        if dry_run:
            resurfaced += 1
            continue
        if res.dispatched:
            store.clear_snooze_and_redispatch(int(row["id"]), res.conversation_id)
            resurfaced += 1
        elif res.error:
            errors.append(f"snooze[#{row['id']}]: {res.error}")
    return resurfaced, errors


def run_scan_cycle(
    cfg: AppConfig,
    store: StateStore,
    *,
    sources: set[str] | None = None,
    dry_run: bool = False,
    dispatch: bool = True,
    seed: bool = False,
    ignore_quiet_hours: bool = False,
    skip_classifier: bool = False,
    classifier: ActionClassifier | None = None,
) -> ScanSummary:
    """Execute one complete two-stage proactive scan across enabled sources."""
    started_at = datetime.now(UTC)
    active_sources = sources or {"email", "drive", "calendar", "local_file"}
    scanned_counts: dict[str, int] = {
        "email": 0,
        "waiting_sent": 0,
        "drive": 0,
        "calendar": 0,
        "local_file": 0,
    }
    errors: list[str] = []
    candidates: list[ActionItem] = []
    skipped_filtered = 0
    auto_resolved = 0

    # 0. Auto-resolution sync: detect threads resolved externally before scanning new mail
    if "email" in active_sources and cfg.scanner.auto_resolve_external_replies:
        auto_resolved, resolve_errors = sync_external_resolutions(cfg, store, dry_run=dry_run)
        errors.extend(resolve_errors)

    muted_senders: set[str] = store.list_muted_senders() if cfg.feedback.enabled else set()

    # 1. Scan configured Gmail/Workspace IMAP accounts (INBOX + stale waiting-on-reply sent threads)
    if "email" in active_sources and cfg.email.enabled:
        for acc in cfg.email.accounts:
            if not acc.enabled:
                continue
            try:
                existing_drafts: set[str] = set()
                if cfg.email.skip_if_draft_exists:
                    existing_drafts = list_draft_thread_ids(acc, cfg)
                threads = scan_account_threads(acc, cfg)
                scanned_counts["email"] += len(threads)
                inbox_thread_ids = {t.thread_id_hex.lower() for t in threads}
                for thr in threads:
                    decision = evaluate_email_thread(
                        thr,
                        cfg,
                        existing_draft_thread_ids=existing_drafts,
                        muted_senders=muted_senders,
                    )
                    if decision.keep and decision.item is not None:
                        candidates.append(decision.item)
                    else:
                        skipped_filtered += 1

                if cfg.email.scan_waiting_sent:
                    waiting_threads = scan_waiting_sent_threads(acc, cfg)
                    scanned_counts["waiting_sent"] += len(waiting_threads)
                    for w_thr in waiting_threads:
                        if w_thr.thread_id_hex.lower() in inbox_thread_ids:
                            continue
                        w_dec = evaluate_waiting_sent_thread(
                            w_thr, cfg, existing_draft_thread_ids=existing_drafts
                        )
                        if w_dec.keep and w_dec.item is not None:
                            candidates.append(w_dec.item)
                        else:
                            skipped_filtered += 1
            except GmailConfigError as exc:
                errors.append(f"email[{acc.email}]: {exc}")
            except Exception as exc:
                errors.append(f"email[{acc.email}]: {type(exc).__name__}: {exc}")

    # 2. Scan Google Drive / Docs / Sheets
    if "drive" in active_sources and cfg.google_workspace.enabled and cfg.google_workspace.drive.enabled:
        try:
            activities = scan_drive_activity(cfg)
            scanned_counts["drive"] = len(activities)
            for act in activities:
                decision = evaluate_drive_activity(act, cfg)
                if decision.keep and decision.item is not None:
                    candidates.append(decision.item)
                else:
                    skipped_filtered += 1
        except WorkspaceAuthError as exc:
            errors.append(f"drive: {exc}")
        except Exception as exc:
            errors.append(f"drive: {type(exc).__name__}: {exc}")

    # 3. Scan Google Calendar upcoming prep window
    if (
        "calendar" in active_sources
        and cfg.google_workspace.enabled
        and cfg.google_workspace.calendar.enabled
    ):
        try:
            events = scan_upcoming_calendar_events(cfg)
            scanned_counts["calendar"] = len(events)
            for ev in events:
                decision = evaluate_calendar_event(ev, cfg)
                if decision.keep and decision.item is not None:
                    candidates.append(decision.item)
                else:
                    skipped_filtered += 1
        except WorkspaceAuthError as exc:
            errors.append(f"calendar: {exc}")
        except Exception as exc:
            errors.append(f"calendar: {type(exc).__name__}: {exc}")

    # 3b. Scan opt-in local drop folders (PDFs, invoices, permits, text notes)
    if "local_file" in active_sources and cfg.local_drop.enabled:
        try:
            local_files = scan_local_drop_folders(cfg)
            scanned_counts["local_file"] = len(local_files)
            for lf in local_files:
                l_dec = evaluate_local_file(lf, cfg)
                if l_dec.keep and l_dec.item is not None:
                    candidates.append(l_dec.item)
                else:
                    skipped_filtered += 1
        except Exception as exc:
            errors.append(f"local_file: {type(exc).__name__}: {exc}")

    # 4. Cross-account dedupe & SQLite fingerprint pre-check (never re-classify seen items)
    deduped_candidates = _dedupe_cross_account_items(candidates, cfg)
    unseen_candidates: list[ActionItem] = []
    skipped_dedupe = 0
    for item in deduped_candidates:
        if store.has_fingerprint(item.source, item.account, item.external_id, item.fingerprint):
            skipped_dedupe += 1
        else:
            unseen_candidates.append(item)

    # 4b. Extract structured invoice metadata & match recent payment confirmations
    if cfg.email.reconcile_invoice_payments and unseen_candidates:
        invoice_candidates = [
            it
            for it in unseen_candidates
            if it.source in {SourceKind.EMAIL, SourceKind.LOCAL_FILE, SourceKind.DRIVE}
            and not bool(it.context.get("followup_mode", False))
            and is_invoice_like(
                it.title,
                f"{it.context.get('body_preview', '')}\n{it.context.get('pdf_attachments_text', '')}\n{it.context.get('extracted_text', '')}",
            )
        ]
        if invoice_candidates:
            recent_payments, pay_errs = collect_all_payment_confirmations(
                cfg, lookback=f"{cfg.email.payment_lookback_days}d"
            )
            errors.extend(pay_errs)
            enriched: list[ActionItem] = []
            for it in unseen_candidates:
                if it in invoice_candidates:
                    subj_str = str(it.context.get("subject") or it.title)
                    cp_str = f"{it.context.get('sender', '')} <{it.context.get('sender_email', '')}>".strip()
                    inv_date = str(it.context.get("date_iso") or it.context.get("modified_iso") or "")
                    body_str = str(it.context.get("body_preview") or "")
                    pdf_str = str(it.context.get("pdf_attachments_text") or it.context.get("extracted_text") or "")
                    fields = extract_invoice_fields(
                        subject=subj_str,
                        counterparty=cp_str,
                        body_text=body_str,
                        pdf_text=pdf_str,
                        invoice_date_iso=inv_date,
                    )
                    open_bal = store.get_vendor_open_balance(
                        fields.vendor_key, exclude_thread_id_hex=it.external_id
                    )
                    ctx_upd: dict[str, Any] = {
                        **it.context,
                        "invoice_fields": {
                            **fields.model_dump(),
                            "vendor_open_balance": open_bal,
                        },
                    }
                    if recent_payments:
                        pm = match_payments_for_invoice(
                            invoice_date_iso=inv_date,
                            counterparty=cp_str,
                            subject=subj_str,
                            body_text=f"{body_str}\n{pdf_str}",
                            payments=recent_payments,
                        )
                        if pm is not None:
                            ctx_upd["matched_payment"] = payment_match_summary_dict(pm)
                    it = it.model_copy(update={"context": ctx_upd})
                enriched.append(it)
            unseen_candidates = enriched

    # 5. Stage 2: Zero-tool Gemini 4 structured-JSON pre-classifier on unseen candidates
    assessments: dict[str, ItemAssessment] = {}
    use_classifier = cfg.classifier.enabled and not skip_classifier and not seed and bool(unseen_candidates)
    if use_classifier:
        try:
            active_classifier = classifier or GeminiActionClassifier(cfg)
            fb_signals = (
                store.feedback_prompt_summary(cfg.feedback.max_prompt_signals)
                if cfg.feedback.enabled
                else []
            )
            try:
                assessments = active_classifier.classify_items(
                    unseen_candidates, feedback_signals=fb_signals
                )
            except TypeError:
                assessments = active_classifier.classify_items(unseen_candidates)
        except Exception as exc:
            errors.append(f"classifier: {type(exc).__name__}: {exc}")
            if not cfg.classifier.fail_open_on_error:
                unseen_candidates = []

    evaluated_items: list[tuple[ActionItem, bool, str]] = []
    for item in unseen_candidates:
        key = item_classification_key(item)
        assessment = assessments.get(key)
        if assessment is not None:
            topic_slug = resolve_topic_slug(item, cfg, classifier_topic=assessment.topic)
            norm_deadline = _normalize_deadline_iso(assessment.deadline_iso, cfg.timezone)
            updated_ctx = {
                **item.context,
                "topic": topic_slug,
                "classifier_reason": assessment.reason,
                "classifier_should_dispatch": assessment.should_dispatch,
            }
            if norm_deadline:
                updated_ctx["deadline_iso"] = norm_deadline
                updated_ctx["deadline_summary"] = assessment.deadline_summary
            clean_title = (assessment.display_title or "").strip()[:90] or item.title
            updated = item.model_copy(
                update={
                    "title": clean_title,
                    "priority": assessment.priority,
                    "topic": topic_slug,
                    "recommended_action": assessment.refined_action or item.recommended_action,
                    "context": updated_ctx,
                }
            )
            passes = assessment.should_dispatch and _meets_min_priority(
                assessment.priority, cfg.classifier.min_dispatch_priority
            )
            evaluated_items.append((updated, passes, assessment.reason or "classifier_rejected"))
        else:
            topic_slug = resolve_topic_slug(item, cfg)
            updated = item.model_copy(
                update={
                    "topic": topic_slug,
                    "context": {**item.context, "topic": topic_slug},
                }
            )
            evaluated_items.append((updated, True, "heuristic_only"))

    evaluated_items.sort(
        key=lambda tup: (0 if tup[1] else 1, priority_rank(tup[0].priority), tup[0].source.value, tup[0].title)
    )

    # 6. Persist & rate-limited dispatch (or --seed / --dry-run)
    new_actionable = 0
    dispatched = 0
    skipped_rate_limit = 0
    dispatched_items: list[dict[str, Any]] = []

    quiet = (not ignore_quiet_hours) and is_within_quiet_hours(cfg)
    dispatches_today = store.count_dispatches_since(hours=24)

    for item, should_dispatch_item, reason in evaluated_items:
        if dry_run:
            if should_dispatch_item:
                new_actionable += 1
            else:
                skipped_filtered += 1
            dispatched_items.append(
                {
                    "source": item.source.value,
                    "topic": item.topic,
                    "priority": item.priority.value,
                    "title": item.title,
                    "summary": item.summary,
                    "url": item.url,
                    "would_dispatch": should_dispatch_item,
                    "classifier_reason": reason,
                    "method": "dry_run",
                }
            )
            continue

        is_new, item_id = store.upsert_if_changed(item)
        if not is_new:
            skipped_dedupe += 1
            continue

        if seed:
            store.update_status(item_id, ItemStatus.SKIPPED, notes="seeded_initial_backlog")
            skipped_filtered += 1
            continue

        if not should_dispatch_item:
            inv_f = item.context.get("invoice_fields")
            mp = item.context.get("matched_payment")
            if isinstance(inv_f, dict) and isinstance(mp, dict) and item.source == SourceKind.EMAIL:
                store.upsert_invoice(
                    account=item.account,
                    thread_id_hex=item.external_id,
                    message_id=str(item.context.get("latest_message_id") or ""),
                    item_id=item_id,
                    vendor=str(inv_f.get("vendor") or item.title),
                    vendor_email=str(inv_f.get("vendor_email") or ""),
                    vendor_key=str(inv_f.get("vendor_key") or ""),
                    subject=str(item.context.get("subject") or item.title),
                    invoice_number=str(inv_f.get("invoice_number") or ""),
                    invoice_date_iso=str(item.context.get("date_iso") or datetime.now(UTC).isoformat()),
                    due_date_iso=str(inv_f.get("due_date_iso") or ""),
                    amount_due=inv_f.get("amount_due"),
                    currency=str(inv_f.get("currency") or "CAD"),
                    payment_instructions=str(inv_f.get("payment_instructions") or ""),
                    payment_rail_hint=str(inv_f.get("payment_rail_hint") or "email"),
                    status="paid",
                    amount_paid=float(mp.get("total_paid") or inv_f.get("amount_due") or 0.0),
                    amount_remaining=0.0,
                    match_confidence=str(mp.get("confidence") or "medium"),
                    match_reason=str(mp.get("reason") or ""),
                    proof=mp.get("transfers") or [],
                    gmail_url=item.url,
                    topic=item.topic,
                    pdf_extracted=bool(item.context.get("pdf_attachments_text")),
                )
            store.update_status(item_id, ItemStatus.SKIPPED, notes=f"filtered_by_classifier: {reason}")
            skipped_filtered += 1
            continue

        new_actionable += 1

        inv_f = item.context.get("invoice_fields")
        dl_iso = item.context.get("deadline_iso")
        if isinstance(inv_f, dict) and item.source == SourceKind.EMAIL:
            inv_due_raw = str(inv_f.get("due_date_iso") or "")
            if not dl_iso and inv_due_raw:
                dl_iso = _normalize_deadline_iso(inv_due_raw, cfg.timezone)
            inv_status = (
                "offline_verify"
                if inv_f.get("payment_rail_hint") == "offline_billpay"
                else "unpaid"
            )
            store.upsert_invoice(
                account=item.account,
                thread_id_hex=item.external_id,
                message_id=str(item.context.get("latest_message_id") or ""),
                item_id=item_id,
                vendor=str(inv_f.get("vendor") or item.title),
                vendor_email=str(inv_f.get("vendor_email") or ""),
                vendor_key=str(inv_f.get("vendor_key") or ""),
                subject=str(item.context.get("subject") or item.title),
                invoice_number=str(inv_f.get("invoice_number") or ""),
                invoice_date_iso=str(item.context.get("date_iso") or datetime.now(UTC).isoformat()),
                due_date_iso=inv_due_raw,
                amount_due=inv_f.get("amount_due"),
                currency=str(inv_f.get("currency") or "CAD"),
                payment_instructions=str(inv_f.get("payment_instructions") or ""),
                payment_rail_hint=str(inv_f.get("payment_rail_hint") or "email"),
                status=inv_status,
                amount_paid=0.0,
                amount_remaining=inv_f.get("amount_due"),
                gmail_url=item.url,
                topic=item.topic,
                pdf_extracted=bool(item.context.get("pdf_attachments_text")),
            )

        if cfg.deadlines.enabled and isinstance(dl_iso, str) and dl_iso:
            dl_summary = str(item.context.get("deadline_summary") or item.summary)[:300]
            if isinstance(inv_f, dict) and inv_f.get("due_upon_receipt") and not item.context.get("deadline_summary"):
                dl_summary = f"Invoice due upon receipt — 7-day unpaid check ({inv_f.get('vendor', item.title)})"
            store.upsert_deadline(
                item_id=item_id,
                source=item.source.value,
                account=item.account,
                external_id=item.external_id,
                topic=item.topic,
                title=item.title,
                due_iso=dl_iso,
                summary=dl_summary,
            )

        if not dispatch:
            continue
        if quiet:
            skipped_rate_limit += 1
            continue
        if dispatched >= cfg.scanner.max_dispatches_per_cycle:
            skipped_rate_limit += 1
            continue
        if dispatches_today + dispatched >= cfg.scanner.max_dispatches_per_day:
            skipped_rate_limit += 1
            continue

        existing_row = store.get_item(item_id)
        existing_conv_id = str(existing_row.get("conversation_id") or "") if existing_row else ""
        res = dispatch_action_item(
            item,
            item_id,
            cfg,
            existing_conversation_id=existing_conv_id or None,
            dry_run=False,
        )
        if res.dispatched:
            store.mark_dispatched(item_id, res.conversation_id, notes=f"dispatched via {res.method} [topic:{item.topic}]")
            if cfg.deadlines.enabled and isinstance(dl_iso, str) and dl_iso and res.conversation_id:
                store.upsert_deadline(
                    item_id=item_id,
                    source=item.source.value,
                    account=item.account,
                    external_id=item.external_id,
                    topic=item.topic,
                    title=item.title,
                    due_iso=dl_iso,
                    summary=str(item.context.get("deadline_summary") or item.summary)[:300],
                    conversation_id=res.conversation_id,
                )
            dispatched += 1
            dispatched_items.append(
                {
                    "item_id": item_id,
                    "source": item.source.value,
                    "topic": item.topic,
                    "priority": item.priority.value,
                    "title": item.title,
                    "conversation_id": res.conversation_id,
                    "method": res.method,
                }
            )
        else:
            errors.append(f"dispatch[#{item_id} {item.title}]: {res.error}")

    deadline_nudges = 0
    snoozed_resurfaced = 0
    if dispatch and not seed:
        deadline_nudges, dl_errors = process_due_deadlines(
            cfg, store, dry_run=dry_run, quiet=quiet
        )
        errors.extend(dl_errors)
        snoozed_resurfaced, sn_errors = process_due_snoozes(
            cfg, store, dry_run=dry_run, quiet=quiet
        )
        errors.extend(sn_errors)

    summary = ScanSummary(
        started_at=started_at,
        finished_at=datetime.now(UTC),
        dry_run=dry_run,
        scanned_counts=scanned_counts,
        new_actionable=new_actionable,
        dispatched=dispatched,
        skipped_dedupe=skipped_dedupe,
        skipped_filtered=skipped_filtered,
        skipped_rate_limit=skipped_rate_limit,
        auto_resolved=auto_resolved,
        deadline_nudges=deadline_nudges,
        snoozed_resurfaced=snoozed_resurfaced,
        errors=errors,
        dispatched_items=dispatched_items,
    )
    if not dry_run:
        store.record_run(summary)
    return summary
