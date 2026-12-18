"""Tests for v1.3.0: email PDF OCR, auto-resolution sync, deadline nudges, feedback loop, and 5-year audit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from proactive_assistant.config import AppConfig, EmailAccountConfig, UserIdentityConfig
from proactive_assistant.connectors.gmail_imap import extract_pdf_attachments_from_message
from proactive_assistant.filters.classifier import (
    ItemAssessment,
    item_classification_key,
    serialize_candidates_for_prompt,
)
from proactive_assistant.filters.heuristics import evaluate_email_thread
from proactive_assistant.filters.topics import classify_topic_deterministic
from proactive_assistant.history_audit import (
    AuditCandidate,
    HistoryAuditAssessment,
    candidate_key,
    run_history_audit,
)
from proactive_assistant.models import (
    ActionItem,
    DispatchResult,
    EmailMessageSummary,
    EmailThreadSnapshot,
    ItemStatus,
    Priority,
    SourceKind,
)
from proactive_assistant.scanner import (
    process_due_deadlines,
    run_scan_cycle,
    sync_external_resolutions,
)
from proactive_assistant.state import StateStore

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
    b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
    b"4 0 obj << /Length 79 >> stream\n"
    b"BT /F1 12 Tf 72 720 Td (URGENT Invoice 250168 for Home Renovation permit review due Friday.) Tj ET\n"
    b"endstream endobj\n"
    b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
    b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000370 00000 n \n"
    b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n440\n%%EOF\n"
)


def _sample_cfg(tmp_path: Path | None = None) -> AppConfig:
    kwargs: dict[str, Any] = {
        "user_identity": UserIdentityConfig(
            name="Alice Example",
            emails=["alice@example.com", "alice.personal@example.com"],
            mention_aliases=["Alice", "alice@example.com"],
        )
    }
    if tmp_path is not None:
        kwargs["state_db_path"] = str(tmp_path / "state.db")
    return AppConfig(**kwargs)


def test_email_pdf_attachment_extraction_flows_into_heuristics_and_topics() -> None:
    msg = EmailMessage()
    msg["From"] = "Billing <billing@contractor.example>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "Attached document"
    msg.set_content("Please see attached.")
    msg.add_attachment(MINIMAL_PDF, maintype="application", subtype="pdf", filename="Invoice_250168.pdf")

    pdf_text, used_ocr = extract_pdf_attachments_from_message(msg)
    assert "Home Renovation" in pdf_text
    assert "[PDF Attachment: Invoice_250168.pdf]" in pdf_text
    assert used_ocr is False

    cfg = _sample_cfg()
    thr = EmailThreadSnapshot(
        account_name="primary",
        account_email="alice@example.com",
        thread_id_dec="991",
        thread_id_hex="3df",
        gmail_url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/3df",
        subject="Attached document",
        latest_message=EmailMessageSummary(
            uid="42",
            message_id="<pdf-42@contractor.example>",
            sender="Billing <billing@contractor.example>",
            sender_email="billing@contractor.example",
            subject="Attached document",
            date_iso="2026-12-17T12:00:00-05:00",
            snippet="Please see attached.",
            body_text="Please see attached.",
            attachment_names=["Invoice_250168.pdf"],
            pdf_attachments_text=pdf_text,
        ),
    )
    dec = evaluate_email_thread(thr, cfg)
    assert dec.keep is True
    assert dec.item is not None
    assert dec.item.priority == Priority.HIGH
    assert "Home Renovation" in dec.item.context["pdf_attachments_text"]
    assert classify_topic_deterministic(dec.item, cfg) == "home-personal"


def test_self_tuning_feedback_soft_calibration_and_reversible_mute(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path)
    store = StateStore(cfg.resolved_db_path())

    for idx in range(1, 3):
        _, item_id = store.upsert_if_changed(
            ActionItem(
                source=SourceKind.EMAIL,
                account="alice@example.com",
                external_id=f"thr-{idx}",
                fingerprint=f"fp-{idx}",
                title=f"Cold outreach {idx}",
                summary="Hi",
                recommended_action="Reply",
                context={"sender_email": "noisy@sales.example"},
            )
        )
        store.update_status(item_id, ItemStatus.DISMISSED, auto_mute_threshold=3)

    assert "noisy@sales.example" not in store.list_muted_senders()
    signals = store.feedback_prompt_summary()
    assert any(s["sender_email"] == "noisy@sales.example" and s["dismissed_count"] == 2 for s in signals)

    prompt = serialize_candidates_for_prompt([], "1122334455667788", feedback_signals=signals)
    assert "<user_feedback_history>" in prompt
    assert "noisy@sales.example" in prompt

    _, item3 = store.upsert_if_changed(
        ActionItem(
            source=SourceKind.EMAIL,
            account="alice@example.com",
            external_id="thr-3",
            fingerprint="fp-3",
            title="Cold outreach 3",
            summary="Hi",
            recommended_action="Reply",
            context={"sender_email": "noisy@sales.example"},
        )
    )
    store.update_status(item3, ItemStatus.DISMISSED, auto_mute_threshold=3)
    muted = store.list_muted_senders()
    assert "noisy@sales.example" in muted

    thr = EmailThreadSnapshot(
        account_name="primary",
        account_email="alice@example.com",
        thread_id_dec="1000",
        thread_id_hex="3e8",
        gmail_url="https://mail.google.com",
        subject="Another pitch?",
        latest_message=EmailMessageSummary(
            uid="99",
            message_id="<p99@sales.example>",
            sender="Noisy <noisy@sales.example>",
            sender_email="noisy@sales.example",
            subject="Another pitch?",
            body_text="Can we jump on a call?",
        ),
    )
    dec = evaluate_email_thread(thr, cfg, muted_senders=muted)
    assert dec.keep is False
    assert "feedback_muted_sender" in dec.reason

    store.set_sender_muted("noisy@sales.example", muted=False)
    assert "noisy@sales.example" not in store.list_muted_senders()


def test_auto_resolution_sync_marks_done_resolves_deadline_and_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _sample_cfg(tmp_path)
    cfg.email.accounts = [EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW")]
    store = StateStore(cfg.resolved_db_path())

    _, item_id = store.upsert_if_changed(
        ActionItem(
            source=SourceKind.EMAIL,
            account="alice@example.com",
            external_id="abc123",
            fingerprint="fp-1",
            title="[Email] Confirm quote",
            summary="Confirm",
            recommended_action="Draft",
            context={"sender_email": "vendor@example.com", "latest_uid": "50"},
        )
    )
    store.mark_dispatched(item_id, "conv-live-77")
    store.upsert_deadline(
        item_id=item_id,
        source="email",
        account="alice@example.com",
        external_id="abc123",
        topic="finance-bills",
        title="Confirm quote",
        due_iso=(datetime.now(UTC) + timedelta(hours=30)).isoformat(),
        conversation_id="conv-live-77",
    )

    archived_ids: list[str] = []
    monkeypatch.setattr(
        "proactive_assistant.scanner.check_thread_resolutions",
        lambda _acc, _cfg, _checks: {
            "abc123": {"resolved": True, "reason": "external_reply_sent_by_user"}
        },
    )
    monkeypatch.setattr(
        "proactive_assistant.scanner.archive_conversation_if_available",
        lambda conv_id: archived_ids.append(conv_id) or True,
    )

    resolved_count, errs = sync_external_resolutions(cfg, store)
    assert resolved_count == 1
    assert errs == []
    assert archived_ids == ["conv-live-77"]

    row = store.get_item(item_id)
    assert row is not None and row["status"] == ItemStatus.DONE.value
    assert store.list_deadlines(status="open") == []
    fb = store.list_sender_feedback()
    assert any(r["sender_email"] == "vendor@example.com" and r["acted_count"] == 1 for r in fb)


def test_deadline_extraction_and_48h_24h_nudges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _sample_cfg(tmp_path)
    cfg.google_workspace.enabled = False
    cfg.local_drop.enabled = False
    cfg.email.skip_if_draft_exists = False
    cfg.email.scan_waiting_sent = False
    cfg.scanner.auto_resolve_external_replies = False
    cfg.email.accounts = [EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW")]
    store = StateStore(cfg.resolved_db_path())

    due_in_30h = (datetime.now(UTC) + timedelta(hours=30)).isoformat()

    def _fake_scan(acc: Any, _cfg: AppConfig) -> list[EmailThreadSnapshot]:
        return [
            EmailThreadSnapshot(
                account_name=acc.name,
                account_email=acc.email,
                thread_id_dec="555",
                thread_id_hex="22b",
                gmail_url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/22b",
                subject="Quote expires tomorrow",
                latest_message=EmailMessageSummary(
                    uid="10",
                    message_id="<q10@vendor.example>",
                    sender="Vendor <v@vendor.example>",
                    sender_email="v@vendor.example",
                    subject="Quote expires tomorrow",
                    body_text="Pricing valid until tomorrow at 5 PM.",
                ),
            )
        ]

    class _FakeCls:
        def classify_items(self, items: list[ActionItem], **_kwargs: Any) -> dict[str, ItemAssessment]:
            k = item_classification_key(items[0])
            return {
                k: ItemAssessment(
                    item_key=k,
                    should_dispatch=True,
                    priority=Priority.HIGH,
                    topic="finance-bills",
                    reason="Quote expires soon.",
                    deadline_iso=due_in_30h,
                    deadline_summary="Vendor quote expires",
                )
            }

        def health_check(self) -> str:
            return "gemini-4-argon"

    nudged_calls: list[tuple[int, int]] = []
    monkeypatch.setattr("proactive_assistant.scanner.scan_account_threads", _fake_scan)
    monkeypatch.setattr(
        "proactive_assistant.scanner.dispatch_action_item",
        lambda _it, item_id, _cfg, **_kw: DispatchResult(
            dispatched=True, method="conversation_service", conversation_id=f"conv-{item_id}"
        ),
    )
    monkeypatch.setattr(
        "proactive_assistant.scanner.dispatch_deadline_nudge",
        lambda dl, win, _cfg, dry_run=False: (
            nudged_calls.append((int(dl["id"]), win))
            or DispatchResult(dispatched=True, method="agentapi_continue", conversation_id=dl.get("conversation_id"))
        ),
    )

    summary = run_scan_cycle(cfg, store, sources={"email"}, ignore_quiet_hours=True, classifier=_FakeCls())
    assert summary.dispatched == 1
    assert summary.deadline_nudges == 1
    assert len(nudged_calls) == 1 and nudged_calls[0][1] == 48

    n2, _ = process_due_deadlines(cfg, store)
    assert n2 == 0


def test_resumable_history_audit_dedupes_checkpoints_and_renders_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _sample_cfg(tmp_path)
    cfg.email.draft_account = "alice@example.com"
    cfg.email.accounts = [
        EmailAccountConfig(name="work", email="alice@example.com", password_env="PW1"),
        EmailAccountConfig(name="personal", email="alice.personal@example.com", password_env="PW2"),
    ]
    store = StateStore(cfg.resolved_db_path())

    def _fake_collect(acc: EmailAccountConfig, _cfg: AppConfig, **_kw: Any) -> Any:
        cands = [
            AuditCandidate(
                direction="you_owe_reply",
                account_name=acc.name,
                account_email=acc.email,
                thread_id_dec="1001" if acc.name == "work" else "2001",
                thread_id_hex="3e9" if acc.name == "work" else "7d1",
                uid="10",
                message_id="<shared-tax-001@firm.example>",
                subject="Outstanding 2024 tax query",
                counterparty_display="Accountant",
                counterparty_email="cpa@firm.example",
                date_iso="2025-05-10T14:00:00-04:00",
                last_sent_to_contact_iso="",
                gmail_url=f"https://mail.google.com/mail/u/?authuser={acc.email}#all/3e9",
                body_preview="Could you send the missing charitable receipt for 2024?",
            )
        ]
        if acc.name == "work":
            cands.append(
                AuditCandidate(
                    direction="waiting_on_them",
                    account_name=acc.name,
                    account_email=acc.email,
                    thread_id_dec="1002",
                    thread_id_hex="3ea",
                    uid="11",
                    message_id="<deposit-002@example.com>",
                    subject="Refund of $500 equipment deposit",
                    counterparty_display="Rental Co",
                    counterparty_email="billing@rental.example",
                    date_iso="2025-09-01T10:00:00-04:00",
                    last_sent_to_contact_iso="2025-09-01T10:00:00-04:00",
                    gmail_url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/3ea",
                    body_preview="Hi, we returned the gear last week — when will the $500 deposit be refunded?",
                )
            )
        return cands, {"cpa@firm.example": "2025-08-01T09:00:00-04:00"}, {"sent_messages": 10}

    class _FakeAuditEval:
        calls = 0

        def evaluate_batch(
            self, candidates: list[AuditCandidate], focus: str
        ) -> dict[str, HistoryAuditAssessment]:
            self.calls += 1
            out: dict[str, HistoryAuditAssessment] = {}
            for c in candidates:
                out[candidate_key(c)] = HistoryAuditAssessment(
                    thread_key=candidate_key(c),
                    is_actionable=True,
                    priority=Priority.HIGH,
                    category="tax" if "tax" in c.subject else "refund",
                    topic="finance-bills",
                    reason="Unresolved financial/tax obligation.",
                    suggested_angle="Follow up concisely to confirm status.",
                )
            return out

    monkeypatch.setattr("proactive_assistant.history_audit.collect_account_history_candidates", _fake_collect)
    ev = _FakeAuditEval()
    report_file = tmp_path / "audit_report.md"

    r1 = run_history_audit(cfg, store, years=5, focus="obligations", output_path=report_file, evaluator=ev)
    assert r1["candidates_deduped"] == 2
    assert r1["evaluated_this_run"] == 2
    assert r1["actionable_count"] == 2
    assert r1["you_owe_reply_count"] == 1
    assert r1["waiting_on_them_count"] == 1
    assert ev.calls == 1
    md = report_file.read_text(encoding="utf-8")
    assert "1. You Owe a Reply (1)" in md
    assert "2. Waiting on Them (1)" in md
    assert "2025-08-01" in md

    r2 = run_history_audit(cfg, store, years=5, focus="obligations", output_path=report_file, evaluator=ev)
    assert r2["evaluated_this_run"] == 0
    assert r2["actionable_count"] == 2
    assert ev.calls == 1
