"""Tests for multi-rail payment confirmation parsing, split-transfer matching, auto-resolution, and audit reconciliation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from proactive_assistant.config import AppConfig, EmailAccountConfig
from proactive_assistant.history_audit import reconcile_history_audit_payments
from proactive_assistant.models import ActionItem, ItemStatus, SourceKind
from proactive_assistant.payments import (
    PaymentRecord,
    match_payments_for_invoice,
    parse_payment_confirmation,
)
from proactive_assistant.scanner import sync_external_resolutions
from proactive_assistant.state import StateStore


def test_parse_payment_confirmations_filters_incoming_expired_and_self() -> None:
    own = {"Alice Example"}

    # Outgoing Interac deposited -> parsed cleanly
    p1 = parse_payment_confirmation(
        account="alice@example.com",
        sender="Example Bank <catch@payments.interac.ca>",
        subject="Interac e-Transfer: Your $1,938.92 transfer to ACME ARCHITECTS has been successfully deposited",
        date_iso="2026-12-05T15:00:00-05:00",
        own_names=own,
    )
    assert p1 is not None
    assert p1.rail == "interac"
    assert p1.amount == 1938.92
    assert p1.payee == "ACME ARCHITECTS"

    # Incoming Interac -> rejected
    assert (
        parse_payment_confirmation(
            account="alice@example.com",
            sender="Example Bank <catch@payments.interac.ca>",
            subject="Interac e-Transfer: BOB PARTNER sent you $5,000.00 In response to your request",
            date_iso="2026-12-14T10:00:00-05:00",
            own_names=own,
        )
        is None
    )

    # Expired request -> rejected
    assert (
        parse_payment_confirmation(
            account="alice@example.com",
            sender="Example Bank <catch@payments.interac.ca>",
            subject="Interac e-Transfer: Your request for money to Alice Example has expired.",
            date_iso="2026-12-15T10:00:00-05:00",
            own_names=own,
        )
        is None
    )

    # Self-transfer (including middle initial) -> rejected
    assert (
        parse_payment_confirmation(
            account="alice@example.com",
            sender="Example Bank <catch@payments.interac.ca>",
            subject="Interac e-Transfer: Alice M Example has accepted your transfer of $3,240.19",
            date_iso="2026-08-12T10:00:00-04:00",
            own_names=own,
        )
        is None
    )

    # PayPal receipt -> parsed
    p_pp = parse_payment_confirmation(
        account="alice@example.com",
        sender="PayPal <service@intl.paypal.com>",
        subject="Receipt for Your Payment to Acme Plumbing Ltd",
        date_iso="2026-12-10T10:00:00-05:00",
        own_names=own,
    )
    assert p_pp is not None
    assert p_pp.rail == "paypal"
    assert "Acme Plumbing" in p_pp.payee


def test_match_payments_handles_split_transfers_date_guard_and_false_positives() -> None:
    payments = [
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-07-22T14:00:00-04:00",
            amount=2649.85,
            amount_str="$2,649.85",
            payee="WESTWOOD STRUCTURAL ENGINEERS",
            rail="interac",
            gmail_url="https://mail.google.com/1",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-07-23T09:00:00-04:00",
            amount=514.15,
            amount_str="$514.15",
            payee="WESTWOOD STRUCTURAL ENGINEERS",
            rail="interac",
            gmail_url="https://mail.google.com/2",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-08-31T14:00:00-04:00",
            amount=2138.53,
            amount_str="$2,138.53",
            payee="QUICKMOVE INC.",
            rail="interac",
            gmail_url="https://mail.google.com/3",
        ),
    ]

    # Split-day transfer pair sums exactly to $3,164.00
    m_split = match_payments_for_invoice(
        invoice_date_iso="2026-07-20T10:00:00-04:00",
        counterparty="Westwood <westwoodaccounts@westwood.example>",
        subject="Invoice 250168.04 from Westwood",
        body_text="Total due: $3,164.00 upon receipt.",
        payments=payments,
    )
    assert m_split is not None
    assert m_split.confidence == "high"
    assert len(m_split.payments) == 2
    assert m_split.total_paid == 3164.0

    # Date guard: Aug 31 transfer must NOT falsely clear a Sep 4 remaining balance invoice
    m_too_old = match_payments_for_invoice(
        invoice_date_iso="2026-09-04T10:00:00-04:00",
        counterparty="Jordan <jp@quickmove.example>",
        subject="Re: Moving Estimate — remaining balance",
        body_text="Remaining balance due: $683.37.",
        payments=payments,
    )
    assert m_too_old is None

    # Anti-false-positive guards: address words & generic trade nouns must NOT match unrelated vendors
    extra_payments = [
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-09-27T14:00:00-04:00",
            amount=300.00,
            amount_str="$300.00",
            payee="Maple Lake Cottage Association",
            rail="interac",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-07-30T14:00:00-04:00",
            amount=394.94,
            amount_str="$394.94",
            payee="SPARK ELECTRIC LTD",
            rail="interac",
        ),
    ]
    assert (
        match_payments_for_invoice(
            invoice_date_iso="2026-09-23T10:00:00-04:00",
            counterparty="Pat Arborist <pinearbor@example.com>",
            subject="Re: Tree trimming quote - 100 Maple Lake Drive",
            body_text="Invoice pending",
            payments=extra_payments,
        )
        is None
    )
    assert (
        match_payments_for_invoice(
            invoice_date_iso="2026-07-10T10:00:00-04:00",
            counterparty="connect@utility.example",
            subject="Utility: Important information about your electricity meter",
            body_text="Electricity meter update",
            payments=extra_payments,
        )
        is None
    )
    # Direct sender match for Cottage Association STILL matches cleanly
    m_assoc = match_payments_for_invoice(
        invoice_date_iso="2026-08-23T10:00:00-04:00",
        counterparty="Maple Lake Cottage Association <maplelakecottageassociation@example.com>",
        subject="Road Meeting 2026",
        body_text="Please send $300 e-transfer for road fees.",
        payments=extra_payments,
    )
    assert m_assoc is not None and m_assoc.confidence == "high"


def test_sync_external_resolutions_auto_closes_paid_invoice_without_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(state_db_path=str(tmp_path / "state.db"))
    cfg.email.accounts = [EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW")]
    store = StateStore(cfg.resolved_db_path())

    _, item_id = store.upsert_if_changed(
        ActionItem(
            source=SourceKind.EMAIL,
            account="alice@example.com",
            external_id="inv-thr-1",
            fingerprint="fp-inv-1",
            title="Northside Restoration — Deductible Invoice #MM31388",
            summary="Deductible $1,000.00 due",
            topic="finance-bills",
            recommended_action="Verify payment",
            context={
                "sender": "Billing Team",
                "sender_email": "billing@northsiderestoration.example",
                "subject": "Deductible Invoice",
                "date_iso": "2026-11-23T11:00:00-05:00",
                "body_preview": "Please remit deductible of $1,000.00 by e-transfer.",
                "latest_uid": "55",
            },
        )
    )
    store.mark_dispatched(item_id, "conv-restoration-1")
    store.upsert_deadline(
        item_id=item_id,
        source="email",
        account="alice@example.com",
        external_id="inv-thr-1",
        topic="finance-bills",
        title="Northside Deductible",
        due_iso=(datetime.now(UTC) + timedelta(days=2)).isoformat(),
        conversation_id="conv-restoration-1",
    )

    archived: list[str] = []
    monkeypatch.setattr("proactive_assistant.scanner.check_thread_resolutions", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        "proactive_assistant.scanner.archive_conversation_if_available",
        lambda cid: archived.append(cid) or True,
    )

    paid_rec = PaymentRecord(
        account="alice@example.com",
        date_iso="2026-11-24T15:00:00-05:00",
        amount=1000.0,
        amount_str="$1,000.00",
        payee="NORTHSIDE RESTORATION",
        rail="interac",
        gmail_url="https://mail.google.com/pay1",
    )

    resolved_count, errs = sync_external_resolutions(cfg, store, payments=[paid_rec])
    assert resolved_count == 1
    assert errs == []
    assert archived == ["conv-restoration-1"]
    row = store.get_item(item_id)
    assert row is not None and row["status"] == ItemStatus.DONE.value
    assert "auto_resolved_payment" in (row["notes"] or "")
    assert store.list_deadlines(status="open") == []


def test_reconcile_history_audit_moves_paid_invoices_to_section3(tmp_path: Path) -> None:
    cfg = AppConfig(state_db_path=str(tmp_path / "state.db"))
    store = StateStore(cfg.resolved_db_path())

    store.upsert_history_audit_item(
        run_key="obligations:5y",
        direction="you_owe_reply",
        account="alice@example.com",
        thread_id_hex="aaa1",
        message_id="<m1@northside.example>",
        subject="Deductible Invoice",
        counterparty="Billing <billing@northsiderestoration.example>",
        date_iso="2026-11-23T12:00:00-05:00",
        last_sent_to_contact_iso="",
        gmail_url="https://mail.google.com/inv1",
        topic="finance-bills",
        priority="high",
        is_actionable=True,
        category="insurance",
        reason="Deductible invoice of $1,000.00 awaiting payment.",
        suggested_angle="Confirm payment.",
        snippet="Invoice for $1,000.00",
    )
    store.upsert_history_audit_item(
        run_key="obligations:5y",
        direction="you_owe_reply",
        account="alice@example.com",
        thread_id_hex="aaa2",
        message_id="<m2@dental.example>",
        subject="Overdue balance",
        counterparty="Accounts Dental <accounts@northstardental.example>",
        date_iso="2026-10-09T12:00:00-04:00",
        last_sent_to_contact_iso="",
        gmail_url="https://mail.google.com/inv2",
        topic="finance-bills",
        priority="high",
        is_actionable=True,
        category="financial",
        reason="Overdue $386.80 balance.",
        suggested_angle="Check if paid.",
        snippet="Overdue balance $386.80",
    )
    # Non-invoice scheduling thread from the same vendor must NOT be swept into Section 3
    store.upsert_history_audit_item(
        run_key="obligations:5y",
        direction="you_owe_reply",
        account="alice@example.com",
        thread_id_hex="aaa3",
        message_id="<m3@northside.example>",
        subject="RE: Deductible Invoice",
        counterparty="Project Lead <lead@northsiderestoration.example>",
        date_iso="2026-11-25T12:00:00-05:00",
        last_sent_to_contact_iso="",
        gmail_url="https://mail.google.com/sched1",
        topic="home-personal",
        priority="high",
        is_actionable=True,
        category="property",
        reason="Vendor promised to follow up Monday regarding weather and electrical installation.",
        suggested_angle="Confirm installation schedule.",
        snippet="Our electrician and myself will review the weather on Monday.",
    )

    report_path = tmp_path / "reconciled.md"
    res = reconcile_history_audit_payments(
        cfg,
        store,
        years=5,
        focus="obligations",
        output_path=report_path,
        payments_override=[
            PaymentRecord(
                account="alice@example.com",
                date_iso="2026-11-24T15:00:00-05:00",
                amount=1000.0,
                amount_str="$1,000.00",
                payee="NORTHSIDE RESTORATION",
                rail="interac",
                gmail_url="https://mail.google.com/pay-northside",
            )
        ],
    )
    assert res["matched_paid_count"] == 1
    assert res["remaining_you_owe_count"] == 2
    md = report_path.read_text(encoding="utf-8")
    assert "1. You Owe a Reply — Unresolved / Unverified (2)" in md
    assert "3. Matched Outgoing Transfers — Likely Already Paid (1)" in md
    assert "NORTHSIDE RESTORATION" in md
