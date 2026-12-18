"""Main scan orchestrator across Gmail IMAP, Google Drive/Docs, and Google Calendar."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from proactive_assistant.config import AppConfig
from proactive_assistant.connectors.gmail_imap import (
    GmailConfigError,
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
from proactive_assistant.dispatcher import dispatch_action_item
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
from proactive_assistant.models import ActionItem, ItemStatus, Priority, ScanSummary, SourceKind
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
                        thr, cfg, existing_draft_thread_ids=existing_drafts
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

    # 5. Stage 2: Zero-tool Gemini 4 structured-JSON pre-classifier on unseen candidates
    assessments: dict[str, ItemAssessment] = {}
    use_classifier = cfg.classifier.enabled and not skip_classifier and not seed and bool(unseen_candidates)
    if use_classifier:
        try:
            active_classifier = classifier or GeminiActionClassifier(cfg)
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
            updated = item.model_copy(
                update={
                    "priority": assessment.priority,
                    "topic": topic_slug,
                    "recommended_action": assessment.refined_action or item.recommended_action,
                    "context": {
                        **item.context,
                        "topic": topic_slug,
                        "classifier_reason": assessment.reason,
                        "classifier_should_dispatch": assessment.should_dispatch,
                    },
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
            store.update_status(item_id, ItemStatus.SKIPPED, notes=f"filtered_by_classifier: {reason}")
            skipped_filtered += 1
            continue

        new_actionable += 1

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
        errors=errors,
        dispatched_items=dispatched_items,
    )
    if not dry_run:
        store.record_run(summary)
    return summary
