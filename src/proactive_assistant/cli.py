"""Standalone CLI for initialising, authenticating, testing, and running the proactive scanner."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

from proactive_assistant.config import (
    DEFAULT_CONFIG_PATH,
    EmailAccountConfig,
    atomic_write_secret,
    ensure_secure_dir,
    expand_user_path,
    load_config,
    save_config,
    upsert_env_secret,
)
from proactive_assistant.connectors.gmail_imap import GmailConfigError, verify_imap_login
from proactive_assistant.connectors.google_workspace import (
    WorkspaceAuthError,
    finish_headless_oauth,
    run_oauth_flow,
    start_headless_oauth,
    verify_workspace_auth,
)
from proactive_assistant.dispatcher import dispatch_action_item
from proactive_assistant.filters.classifier import GeminiActionClassifier
from proactive_assistant.filters.topics import resolve_topic_slug
from proactive_assistant.history_audit import (
    reconcile_history_audit_payments,
    run_history_audit,
)
from proactive_assistant.invoices import run_open_invoices_audit
from proactive_assistant.models import ActionItem, ItemStatus, Priority, SourceKind
from proactive_assistant.persona import calibrate_voice_and_contacts
from proactive_assistant.scanner import run_scan_cycle
from proactive_assistant.state import StateStore

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_CONFIG = REPO_ROOT / "config.example.yaml"

log = logging.getLogger("proactive_assistant.cli")


def _slug_env_key(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
    return f"PROACTIVE_IMAP_PASSWORD_{cleaned or 'PRIMARY'}"


def cmd_init(args: argparse.Namespace) -> int:
    raw_cfg = args.config or os.environ.get("PROACTIVE_ASSISTANT_CONFIG")
    cfg_path = expand_user_path(raw_cfg) if raw_cfg else DEFAULT_CONFIG_PATH
    ensure_secure_dir(cfg_path.parent)
    if cfg_path.exists() and not args.force:
        print(f"Config already exists at {cfg_path} (pass --force to overwrite).")
    else:
        if EXAMPLE_CONFIG.exists():
            content = EXAMPLE_CONFIG.read_text(encoding="utf-8")
            atomic_write_secret(cfg_path, content)
        else:
            cfg_default, _ = load_config(cfg_path)
            save_config(cfg_default, cfg_path)
        print(f"Wrote standalone config to {cfg_path} (mode 0600).")

    cfg, _ = load_config(cfg_path)
    ensure_secure_dir(cfg.resolved_db_path().parent)
    StateStore(cfg.resolved_db_path())
    print(f"Initialised SQLite WAL state database at {cfg.resolved_db_path()}.")
    return 0


def cmd_add_account(args: argparse.Namespace) -> int:
    cfg, cfg_path = load_config(args.config)
    email_addr = args.email.strip()
    short_name = (args.name or email_addr.split("@", 1)[0]).strip()
    pw_env = args.password_env or _slug_env_key(short_name)

    existing = [a for a in cfg.email.accounts if a.email.lower() == email_addr.lower()]
    if existing:
        existing[0].name = short_name
        existing[0].password_env = pw_env
        existing[0].enabled = True
    else:
        cfg.email.accounts.append(
            EmailAccountConfig(
                name=short_name,
                email=email_addr,
                imap_host=args.imap_host,
                imap_port=args.imap_port,
                password_env=pw_env,
            )
        )

    if email_addr.lower() not in cfg.user_identity.own_emails_lower():
        cfg.user_identity.emails.append(email_addr)
    if args.user_name:
        cfg.user_identity.name = args.user_name.strip()
    if args.draft_account or not cfg.email.draft_account:
        cfg.email.draft_account = email_addr
    if args.timezone:
        cfg.timezone = args.timezone.strip()

    save_config(cfg, cfg_path)
    print(f"Configured email account '{short_name}' ({email_addr}) using env var {pw_env} in {cfg_path}.")
    print(f"Next: run `proactive-assistant set-imap-password --account {email_addr}`")
    return 0


def cmd_set_api_key(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    if args.from_stdin:
        key = sys.stdin.read().strip()
    else:
        key = getpass.getpass("GEMINI_API_KEY (for Gemini 4 pre-classifier): ").strip()
    if not key:
        print("Empty API key aborted.", file=sys.stderr)
        return 2
    env_path = cfg.resolved_env_path()
    upsert_env_secret(env_path, "GEMINI_API_KEY", key)
    print(f"Stored GEMINI_API_KEY in {env_path} (mode 0600).")
    return 0


def cmd_set_imap_password(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    target = args.account.strip().lower()
    matched = [a for a in cfg.email.accounts if a.email.lower() == target or a.name.lower() == target]
    if not matched:
        print(
            f"No configured email account matches '{args.account}'. "
            f"First run: proactive-assistant add-account --email {args.account}",
            file=sys.stderr,
        )
        return 2
    account = matched[0]

    if args.from_stdin:
        raw_pw = sys.stdin.read().strip()
    else:
        raw_pw = getpass.getpass(f"Google App Password for {account.email}: ").strip()
    cleaned = "".join(raw_pw.split())
    if not cleaned:
        print("Empty password aborted.", file=sys.stderr)
        return 2

    env_path = cfg.resolved_env_path()
    upsert_env_secret(env_path, account.password_env, cleaned)
    print(f"Stored {account.password_env} in {env_path} (mode 0600).")

    if not args.skip_verify:
        try:
            info = verify_imap_login(account, cfg)
            print(f"Verified read-only IPv4 IMAP login for {account.email}: {info['inbox_messages']} INBOX message(s).")
        except Exception as exc:
            print(f"WARNING: Saved secret, but IMAP verification failed: {exc}", file=sys.stderr)
            return 1
    return 0


def cmd_auth_google(args: argparse.Namespace) -> int:
    cfg, cfg_path = load_config(args.config)
    if args.account:
        cfg.google_workspace.account_email = args.account.strip()
        cfg.google_workspace.enabled = True
        save_config(cfg, cfg_path)

    secret_override = expand_user_path(args.client_secret) if args.client_secret else None
    if secret_override and args.copy_client_secret:
        dest = cfg.resolved_client_secret_path()
        ensure_secure_dir(dest.parent)
        shutil.copy2(secret_override, dest)
        os.chmod(dest, 0o600)
        secret_override = dest
        print(f"Copied OAuth client JSON to {dest} (mode 0600).")

    if args.print_url:
        auth_url = start_headless_oauth(cfg, client_secret_override=secret_override)
        print("Authorise read-only Google Workspace access (Drive, Docs, Sheets, Calendar):\n")
        print(auth_url)
        print(
            "\nAfter approving in your browser, it will redirect to http://127.0.0.1:8766 "
            "(connection refused is expected). Copy the ENTIRE URL from your address bar and run:\n"
            '  proactive-assistant auth-google --complete-url "<redirect_url>"'
        )
        return 0

    if args.complete_url:
        token_path, email_addr = finish_headless_oauth(
            cfg, args.complete_url, client_secret_override=secret_override
        )
        cfg.google_workspace.enabled = True
        if email_addr and not cfg.google_workspace.account_email:
            cfg.google_workspace.account_email = email_addr
        save_config(cfg, cfg_path)
        print(f"Saved read-only Google Workspace OAuth token to {token_path} (mode 0600).")
        print(f"Verified Google Workspace read-only access for {email_addr}.")
        return 0

    token_path = run_oauth_flow(
        cfg,
        client_secret_override=secret_override,
        port=args.port,
        open_browser=not args.no_browser,
    )
    info = verify_workspace_auth(cfg)
    cfg.google_workspace.enabled = True
    if info.get("email") and not cfg.google_workspace.account_email:
        cfg.google_workspace.account_email = info["email"]
    save_config(cfg, cfg_path)
    print(f"Saved read-only Google Workspace OAuth token to {token_path} (mode 0600).")
    print(f"Verified Google Workspace read-only access for {info['email']} ({info['display_name']}).")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    sources = {"email", "drive", "calendar"} if args.source == "all" else {args.source}
    summary = run_scan_cycle(
        cfg,
        store,
        sources=sources,
        dry_run=args.dry_run,
        dispatch=not args.no_dispatch,
        seed=args.seed,
        ignore_quiet_hours=args.ignore_quiet_hours,
        skip_classifier=args.no_classifier,
    )
    print(json.dumps(summary.model_dump(mode="json"), indent=2))
    return 1 if summary.errors and summary.dispatched == 0 and not args.dry_run and not args.seed else 0


def cmd_dispatch_one(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    row = store.get_item(args.item_id)
    if row is None:
        print(f"Item #{args.item_id} not found in SQLite queue.", file=sys.stderr)
        return 2
    if row["status"] == ItemStatus.DISPATCHED.value and not args.force:
        print(
            f"Item #{args.item_id} was already dispatched (conversation_id={row.get('conversation_id')}). "
            "Pass --force to dispatch again.",
            file=sys.stderr,
        )
        return 1

    item = ActionItem(
        source=SourceKind(row["source"]),
        account=row["account"],
        external_id=row["external_id"],
        fingerprint=row["fingerprint"],
        title=row["title"],
        summary=row["summary"],
        priority=Priority(row["priority"]),
        topic=row.get("topic") or "general",
        recommended_action=row["recommended_action"],
        url=row.get("url") or "",
        context=row.get("context") or {},
    )
    if item.topic == "general":
        item = item.model_copy(update={"topic": resolve_topic_slug(item, cfg)})
    existing_conv_id = None if args.new_thread else (row.get("conversation_id") or None)
    res = dispatch_action_item(
        item,
        args.item_id,
        cfg,
        existing_conversation_id=existing_conv_id,
        dry_run=args.dry_run,
    )
    if res.dispatched and not args.dry_run:
        store.mark_dispatched(args.item_id, res.conversation_id, notes=f"manual dispatch-one via {res.method} [topic:{item.topic}]")
    print(json.dumps(res.model_dump(mode="json"), indent=2))
    return 0 if (res.dispatched or args.dry_run) else 1


def cmd_daemon(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg, cfg_path = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())

    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        log.info("Received signal %s; shutting down gracefully.", signum)
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    interval = args.interval or cfg.scanner.poll_interval_seconds
    log.info(
        "Starting proactive scanner sidecar (config=%s, db=%s, interval=%ss, dry_run=%s)",
        cfg_path,
        cfg.resolved_db_path(),
        interval,
        args.dry_run,
    )

    if args.startup_delay > 0 and not stop_requested:
        time.sleep(args.startup_delay)

    consecutive_failures = 0
    while not stop_requested:
        cfg, _ = load_config(args.config)
        if not cfg.email.accounts and not cfg.google_workspace.enabled:
            log.info("No email accounts or Google Workspace sources configured yet; sleeping until configured.")
        else:
            try:
                summary = run_scan_cycle(
                    cfg,
                    store,
                    dry_run=args.dry_run,
                    dispatch=not args.no_dispatch,
                )
                log.info(
                    "Scan complete: scanned=%s new=%d dispatched=%d auto_resolved=%d deadline_nudges=%d snoozed=%d deduped=%d filtered=%d rate_limited=%d errors=%d",
                    summary.scanned_counts,
                    summary.new_actionable,
                    summary.dispatched,
                    summary.auto_resolved,
                    summary.deadline_nudges,
                    summary.snoozed_resurfaced,
                    summary.skipped_dedupe,
                    summary.skipped_filtered,
                    summary.skipped_rate_limit,
                    len(summary.errors),
                )
                if summary.errors:
                    for err in summary.errors:
                        log.warning("Scan error: %s", err)
                consecutive_failures = 0
            except Exception:
                consecutive_failures += 1
                log.exception("Unhandled error during proactive scan cycle (streak=%d)", consecutive_failures)

        sleep_for = min(interval * (2 ** min(consecutive_failures, 3)), 3600)
        deadline = time.monotonic() + sleep_for
        while not stop_requested and time.monotonic() < deadline:
            time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))

    log.info("Proactive scanner sidecar exited cleanly.")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    items = store.list_items(status=args.status, source=args.source, topic=args.topic, limit=args.limit)
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print("No proactive action items match the filter.")
        return 0
    for it in items:
        topic = it.get("topic") or "general"
        print(
            f"#{it['id']:>3} [{it['status']:<10}] [{it['priority']:<6}] [{topic:<15}] [{it['source']:<8}] "
            f"{it['title']} ({it['account']})"
        )
        if it.get("url"):
            print(f"     URL: {it['url']}")
        if it.get("conversation_id"):
            print(f"     Conversation: {it['conversation_id']}")
    return 0


def cmd_audit_history(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    out_path = Path(args.output).expanduser() if args.output else None
    result = run_history_audit(
        cfg,
        store,
        years=args.years,
        focus=args.focus,
        max_candidates_per_account=args.max_candidates,
        batch_size=args.batch_size,
        output_path=out_path,
    )
    print(json.dumps(result, indent=2))
    return 0 if not result["errors"] else 1


def cmd_audit_reconcile(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    out_path = Path(args.output).expanduser() if args.output else None
    result = reconcile_history_audit_payments(
        cfg,
        store,
        years=args.years,
        focus=args.focus,
        output_path=out_path,
    )
    print(json.dumps(result, indent=2))
    return 0 if not result["errors"] else 1


def cmd_invoices(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    months = args.months if args.months > 0 else None
    rows = store.list_invoices(
        status=args.status,
        active_months=months,
        vendor=args.vendor or "",
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No invoices match the filter. Run `proactive-assistant invoices-audit` to populate the ledger.")
        return 0
    for r in rows:
        amt = f"${r['amount_due']:,.2f}" if r.get("amount_due") is not None else "n/a"
        rem = f" (rem ${r['amount_remaining']:,.2f})" if r.get("status") == "partial" and r.get("amount_remaining") is not None else ""
        ref = f" #{r['invoice_number']}" if r.get("invoice_number") else ""
        print(
            f"#{r['id']:>3} [{r['status']:<14}] {str(r['invoice_date_iso'])[:10]}  "
            f"{amt:>10}{rem}  {r['vendor'][:28]}{ref}"
        )
        if r.get("match_reason"):
            print(f"     {r['match_reason']}")
        if r.get("gmail_url"):
            print(f"     URL: {r['gmail_url']}")
    return 0


def cmd_invoices_audit(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    out_path = Path(args.output).expanduser() if args.output else None
    result = run_open_invoices_audit(
        cfg,
        store,
        years=args.years,
        active_months=args.active_months,
        focus=args.focus,
        fetch_pdfs=not args.no_pdfs,
        refresh_pdfs=args.refresh_pdfs,
        output_path=out_path,
    )
    print(json.dumps(result, indent=2))
    return 0 if not result["errors"] else 1


def cmd_invoice_mark_paid(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    updated = store.mark_invoice_manual(
        args.invoice_id,
        status=args.status,
        note=args.note or "",
    )
    if updated is None:
        print(f"Invoice ledger item #{args.invoice_id} not found.", file=sys.stderr)
        return 2
    print(json.dumps(updated, indent=2))
    return 0


def cmd_audit_draft(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    row = store.get_history_audit_item(args.audit_id)
    if row is None:
        print(f"History audit item #{args.audit_id} not found.", file=sys.stderr)
        return 2

    is_waiting = row["direction"] == "waiting_on_them"
    item = ActionItem(
        source=SourceKind.EMAIL,
        account=row["account"],
        external_id=row["thread_id_hex"],
        fingerprint=f"audit-{row['id']}-{row['thread_id_hex']}",
        title=f"[{'Follow-Up' if is_waiting else 'Audit'}] {row['subject'][:85]}",
        summary=f"{row['reason'] or row['snippet'][:200]}",
        priority=Priority(row.get("priority") or "medium"),
        topic=str(row.get("topic") or cfg.scanner.default_topic),
        recommended_action=row.get("suggested_angle")
        or "Read the full Gmail thread, verify whether the obligation is still open, and stage a threaded reply draft (never auto-send).",
        url=row["gmail_url"],
        context={
            "followup_mode": is_waiting,
            "audit_id": row["id"],
            "category": row["category"],
            "account_email": row["account"],
            "thread_id_hex": row["thread_id_hex"],
            "subject": row["subject"],
            "sender": row["counterparty"],
            "date_iso": row["date_iso"],
            "last_sent_to_contact_iso": row["last_sent_to_contact_iso"],
            "snippet": row["snippet"],
        },
    )
    _, item_id = store.upsert_if_changed(item)
    res = dispatch_action_item(item, item_id, cfg, dry_run=args.dry_run)
    if res.dispatched:
        store.mark_dispatched(item_id, res.conversation_id, notes=f"cherry-picked from audit #{row['id']}")
        store.update_history_audit_status(row["id"], "drafted")
    print(json.dumps({"audit_id": row["id"], "item_id": item_id, **res.model_dump()}, indent=2))
    return 0 if (args.dry_run or res.dispatched) else 1


def cmd_deadlines(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    if args.resolve_id is not None:
        ok = store.update_deadline_status(args.resolve_id, "resolved")
        print(json.dumps({"deadline_id": args.resolve_id, "resolved": ok}))
        return 0 if ok else 2
    rows = store.list_deadlines(status=args.status, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No tracked deadlines match the filter.")
        return 0
    for dl in rows:
        nudges = []
        if dl.get("nudged_48h"):
            nudges.append("48h")
        if dl.get("nudged_24h"):
            nudges.append("24h")
        nudge_str = f" nudged={','.join(nudges)}" if nudges else ""
        print(
            f"#{dl['id']:>3} [{dl['status']:<8}] due={str(dl['due_iso'])[:16]} [{dl['topic']}] "
            f"{dl['title']}{nudge_str}"
        )
        if dl.get("summary"):
            print(f"     {dl['summary']}")
    return 0


def cmd_feedback(args: argparse.Namespace) -> int:
    cfg, _ = load_config(args.config)
    store = StateStore(cfg.resolved_db_path())
    if args.action == "mute":
        if not args.sender:
            print("--sender is required for mute.", file=sys.stderr)
            return 2
        store.set_sender_muted(args.sender, muted=True, reason="manual_cli_mute")
        print(f"Muted sender: {args.sender.lower()}")
        return 0
    if args.action == "unmute":
        if not args.sender:
            print("--sender is required for unmute.", file=sys.stderr)
            return 2
        store.set_sender_muted(args.sender, muted=False, reason="manual_cli_unmute")
        print(f"Unmuted sender: {args.sender.lower()}")
        return 0
    rows = store.list_sender_feedback(limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No sender feedback signals recorded yet.")
        return 0
    for r in rows:
        flag = "MUTED" if r["muted"] else "active"
        print(
            f"[{flag:<6}] {r['sender_email']:<36} dismissed={r['dismissed_count']} "
            f"acted={r['acted_count']} streak={r['consecutive_dismissals']}"
        )
    return 0


def cmd_calibrate_voice(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg, _ = load_config(args.config)
    result = calibrate_voice_and_contacts(
        cfg,
        max_samples=args.samples,
        lookback_days=args.lookback_days,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg, cfg_path = load_config(args.config)
    report: dict[str, Any] = {
        "config_path": str(cfg_path),
        "config_exists": cfg_path.exists(),
        "state_db_path": str(cfg.resolved_db_path()),
        "env_file_exists": cfg.resolved_env_path().exists(),
        "antigravity_ls_present": bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
        "agentapi_available": bool(os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or shutil.which("agentapi")),
        "email_accounts": [],
        "google_workspace": {},
        "classifier": {},
    }

    store = StateStore(cfg.resolved_db_path())
    report["tracked_items"] = len(store.list_items(status="all", limit=500))
    report["recent_runs"] = len(store.recent_runs(limit=20))

    if cfg.email.enabled:
        for acc in cfg.email.accounts:
            if not acc.enabled:
                report["email_accounts"].append({"account": acc.email, "enabled": False})
                continue
            try:
                report["email_accounts"].append(verify_imap_login(acc, cfg))
            except (GmailConfigError, Exception) as exc:
                report["email_accounts"].append({"ok": False, "account": acc.email, "error": str(exc)})

    if cfg.google_workspace.enabled:
        try:
            report["google_workspace"] = verify_workspace_auth(cfg)
        except (WorkspaceAuthError, Exception) as exc:
            report["google_workspace"] = {"ok": False, "error": str(exc)}
    else:
        report["google_workspace"] = {"enabled": False}

    if cfg.classifier.enabled and not args.skip_classifier_check:
        try:
            model_used = GeminiActionClassifier(cfg).health_check()
            report["classifier"] = {"ok": True, "backend": cfg.classifier.backend, "model": model_used}
        except Exception as exc:
            report["classifier"] = {"ok": False, "backend": cfg.classifier.backend, "error": str(exc)}
    else:
        report["classifier"] = {"enabled": cfg.classifier.enabled, "checked": False}

    print(json.dumps(report, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proactive-assistant",
        description="Standalone proactive scanner & CLI for the Antigravity Proactive Assistant plugin.",
    )
    parser.add_argument("--config", help="Path to config.yaml override")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialise standalone config.yaml and SQLite state DB")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.yaml")
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser("add-account", help="Add or update a Gmail/Workspace IMAP account in config.yaml")
    p_add.add_argument("--email", required=True, help="Account email address")
    p_add.add_argument("--name", help="Short account alias (defaults to email local-part)")
    p_add.add_argument("--user-name", help="Your display name (for Drive @mention matching)")
    p_add.add_argument("--timezone", help="IANA timezone (e.g. America/Toronto, Europe/London)")
    p_add.add_argument("--imap-host", default="imap.gmail.com")
    p_add.add_argument("--imap-port", type=int, default=993)
    p_add.add_argument("--password-env", help="Override env var name for App Password")
    p_add.add_argument("--draft-account", action="store_true", help="Set as default account for staged drafts")
    p_add.set_defaults(func=cmd_add_account)

    p_pw = sub.add_parser("set-imap-password", help="Store and verify an account's Gmail App Password")
    p_pw.add_argument("--account", required=True, help="Account email or short name")
    p_pw.add_argument("--from-stdin", action="store_true", help="Read password from stdin")
    p_pw.add_argument("--skip-verify", action="store_true", help="Skip live IMAP verification")
    p_pw.set_defaults(func=cmd_set_imap_password)

    p_key = sub.add_parser("set-api-key", help="Store GEMINI_API_KEY in 0600 .env for Gemini 4 pre-classification")
    p_key.add_argument("--from-stdin", action="store_true", help="Read API key from stdin")
    p_key.set_defaults(func=cmd_set_api_key)

    p_auth = sub.add_parser("auth-google", help="Authorise standalone read-only Google Drive/Docs/Calendar OAuth")
    p_auth.add_argument("--account", help="Google Workspace / Gmail address to bind Drive & Calendar reads to")
    p_auth.add_argument("--client-secret", help="Path to Google Cloud Desktop OAuth client JSON")
    p_auth.add_argument("--copy-client-secret", action="store_true", help="Copy client JSON into standalone config dir")
    p_auth.add_argument("--print-url", action="store_true", help="Print remote/SSH PKCE consent URL and exit")
    p_auth.add_argument("--complete-url", help="Complete pending PKCE OAuth using redirect URL or code")
    p_auth.add_argument("--port", type=int, default=8766, help="Local callback port (default 8766)")
    p_auth.add_argument("--no-browser", action="store_true", help="Do not auto-open local browser")
    p_auth.set_defaults(func=cmd_auth_google)

    p_scan = sub.add_parser("scan", help="Run a single proactive scan cycle")
    p_scan.add_argument("--source", choices=["all", "email", "drive", "calendar", "local_file"], default="all")
    p_scan.add_argument("--dry-run", action="store_true", help="Preview actionable items without mutating DB or dispatching")
    p_scan.add_argument("--no-dispatch", action="store_true", help="Record items in DB without launching conversations")
    p_scan.add_argument("--seed", action="store_true", help="Mark current backlog items seen (skipped) without dispatching")
    p_scan.add_argument("--no-classifier", action="store_true", help="Bypass Stage 2 Gemini 4 pre-classifier")
    p_scan.add_argument("--ignore-quiet-hours", action="store_true", help="Dispatch even during configured quiet hours")
    p_scan.set_defaults(func=cmd_scan)

    p_disp = sub.add_parser("dispatch-one", help="Dispatch a single tracked SQLite item by ID for controlled testing")
    p_disp.add_argument("item_id", type=int, help="Numeric item ID from `proactive-assistant queue`")
    p_disp.add_argument("--force", action="store_true", help="Re-dispatch even if already dispatched")
    p_disp.add_argument("--new-thread", action="store_true", help="Force a brand-new conversation instead of continuing an existing one")
    p_disp.add_argument("--dry-run", action="store_true", help="Preview dispatch without calling Antigravity")
    p_disp.set_defaults(func=cmd_dispatch_one)

    p_daemon = sub.add_parser("daemon", help="Run continuous sidecar scanning loop")
    p_daemon.add_argument("--interval", type=int, help="Override poll interval in seconds")
    p_daemon.add_argument("--startup-delay", type=int, default=10, help="Initial wait seconds before first scan")
    p_daemon.add_argument("--dry-run", action="store_true")
    p_daemon.add_argument("--no-dispatch", action="store_true")
    p_daemon.set_defaults(func=cmd_daemon)

    p_queue = sub.add_parser("queue", help="Inspect tracked proactive action items")
    p_queue.add_argument("--status", default="all", choices=["all", "new", "dispatched", "drafted", "snoozed", "done", "dismissed", "skipped"])
    p_queue.add_argument("--source", default="all", choices=["all", "email", "drive", "calendar", "local_file"])
    p_queue.add_argument("--topic", default="all", help="Filter by topic group slug (e.g. work-projects, finance-bills, all)")
    p_queue.add_argument("--limit", type=int, default=30)
    p_queue.add_argument("--json", action="store_true")
    p_queue.set_defaults(func=cmd_queue)

    p_audit = sub.add_parser(
        "audit-history",
        help="Run a resumable multi-year email archaeology audit and write a ranked Markdown report",
    )
    p_audit.add_argument("--years", type=int, default=5, help="Lookback window in years (default 5)")
    p_audit.add_argument(
        "--focus",
        choices=["obligations", "relationships", "all"],
        default="obligations",
        help="Audit focus profile (default: obligations)",
    )
    p_audit.add_argument("--max-candidates", type=int, default=900, help="Max screened candidates per account")
    p_audit.add_argument("--batch-size", type=int, default=10, help="Gemini 4 classification batch size")
    p_audit.add_argument("--output", help="Custom output path for the Markdown report")
    p_audit.set_defaults(func=cmd_audit_history)

    p_arec = sub.add_parser(
        "audit-reconcile",
        help="Reconcile stored history audit invoices against outgoing Interac/PayPal/bank payment transfers",
    )
    p_arec.add_argument("--years", type=int, default=5, help="Lookback window in years (default 5)")
    p_arec.add_argument("--focus", choices=["obligations", "relationships", "all"], default="obligations")
    p_arec.add_argument("--output", help="Custom output path for the reconciled Markdown report")
    p_arec.set_defaults(func=cmd_audit_reconcile)

    p_inv = sub.add_parser("invoices", help="List tracked invoices from the persistent Open Invoices Ledger")
    p_inv.add_argument(
        "--status",
        default="open",
        choices=["open", "actionable", "unpaid", "partial", "offline_verify", "paid", "dismissed", "all"],
    )
    p_inv.add_argument("--months", type=int, default=18, help="Filter to last N months (0 = all years)")
    p_inv.add_argument("--vendor", help="Filter by vendor name substring")
    p_inv.add_argument("--limit", type=int, default=60)
    p_inv.add_argument("--json", action="store_true")
    p_inv.set_defaults(func=cmd_invoices)

    p_iaud = sub.add_parser(
        "invoices-audit",
        help="Extract invoice PDF totals, reconcile 1-to-1 across all email payment rails, and write Open Invoices Ledger",
    )
    p_iaud.add_argument("--years", type=int, default=5, help="Lookback window in years (default 5)")
    p_iaud.add_argument("--active-months", type=int, default=18, help="Active window in months (default 18)")
    p_iaud.add_argument("--focus", choices=["obligations", "relationships", "all"], default="obligations")
    p_iaud.add_argument("--no-pdfs", action="store_true", help="Skip fetching missing PDF attachments")
    p_iaud.add_argument("--refresh-pdfs", action="store_true", help="Re-fetch and re-parse PDFs even if cached in SQLite")
    p_iaud.add_argument("--output", help="Custom output path for the Markdown Open Invoices Ledger")
    p_iaud.set_defaults(func=cmd_invoices_audit)

    p_imark = sub.add_parser(
        "invoice-mark-paid",
        help="Persistently mark a ledger invoice as paid/dismissed/unpaid (survives future automated scans)",
    )
    p_imark.add_argument("invoice_id", type=int, help="Numeric ledger ID from `proactive-assistant invoices`")
    p_imark.add_argument("--status", default="paid", choices=["paid", "dismissed", "unpaid"])
    p_imark.add_argument("--note", default="", help="Optional payment reference note (e.g. 'Paid via online banking')")
    p_imark.set_defaults(func=cmd_invoice_mark_paid)

    p_adraft = sub.add_parser(
        "audit-draft",
        help="Cherry-pick one history audit ID to research and stage a threaded draft in Antigravity",
    )
    p_adraft.add_argument("audit_id", type=int, help="Numeric audit ID from the history audit report")
    p_adraft.add_argument("--dry-run", action="store_true")
    p_adraft.set_defaults(func=cmd_audit_draft)

    p_dl = sub.add_parser("deadlines", help="List or resolve tracked commitments and deadlines")
    p_dl.add_argument("--status", default="open", choices=["open", "resolved", "dismissed", "all"])
    p_dl.add_argument("--resolve-id", type=int, help="Mark a specific deadline ID resolved")
    p_dl.add_argument("--limit", type=int, default=30)
    p_dl.add_argument("--json", action="store_true")
    p_dl.set_defaults(func=cmd_deadlines)

    p_fb = sub.add_parser("feedback", help="Inspect or adjust self-tuning sender feedback and mutes")
    p_fb.add_argument("action", nargs="?", default="list", choices=["list", "mute", "unmute"])
    p_fb.add_argument("--sender", help="Sender email address for mute/unmute")
    p_fb.add_argument("--limit", type=int, default=40)
    p_fb.add_argument("--json", action="store_true")
    p_fb.set_defaults(func=cmd_feedback)

    p_cal = sub.add_parser(
        "calibrate-voice",
        help="Sample recent Sent mail (read-only) to generate editable persona.md and starter contacts.yaml",
    )
    p_cal.add_argument("--samples", type=int, default=36, help="Max diverse Sent emails to sample (default 36)")
    p_cal.add_argument("--lookback-days", type=int, default=180, help="Sent lookback window in days (default 180)")
    p_cal.add_argument("--dry-run", action="store_true", help="Preview summary without writing persona.md/contacts.yaml")
    p_cal.set_defaults(func=cmd_calibrate_voice)

    p_doc = sub.add_parser("doctor", help="Check config, DB, IMAP accounts, Workspace OAuth, classifier, and Antigravity API")
    p_doc.add_argument("--skip-classifier-check", action="store_true", help="Skip live Gemini 4 health ping")
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
