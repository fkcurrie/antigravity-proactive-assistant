"""Tests for Open Invoices Ledger: PDF extraction, QuickBooks/Sent payment rails, 1-to-1 allocation, and manual overrides."""

from __future__ import annotations

from pathlib import Path

from proactive_assistant.config import AppConfig
from proactive_assistant.dispatcher import build_proactive_prompt
from proactive_assistant.invoices import (
    LedgerInvoice,
    extract_invoice_fields,
    reconcile_invoice_ledger,
    run_open_invoices_audit,
)
from proactive_assistant.models import ActionItem, SourceKind
from proactive_assistant.payments import (
    PaymentRecord,
    parse_payment_confirmation,
    parse_sent_payment_proof,
)
from proactive_assistant.state import StateStore


def test_parse_quickbooks_vendor_receipts_and_sent_proofs() -> None:
    # QuickBooks payment confirmation with invoice number + vendor in parens
    qb = parse_payment_confirmation(
        account="alice@example.com",
        sender="QuickBooks Payments <quickbooks@notification.intuit.com>",
        subject="Payment confirmation: Invoice #3610-(QUICKMOVE INC.)",
        date_iso="2026-09-14T11:00:00-04:00",
        body_snippet="Thank you! Amount paid: $683.37 for Invoice #3610.",
    )
    assert qb is not None
    assert qb.rail == "quickbooks"
    assert qb.evidence_kind == "vendor_receipt"
    assert qb.invoice_ref == "3610"
    assert qb.payee == "QUICKMOVE INC"
    assert qb.amount == 683.37

    # Vendor "Payment Receipt from ..."
    vr = parse_payment_confirmation(
        account="alice@example.com",
        sender="QUICKMOVE INC. <quickbooks@notification.intuit.com>",
        subject="Payment Receipt from QUICKMOVE INC.",
        date_iso="2026-09-04T15:00:00-04:00",
        body_snippet="Payment received: $2,138.53",
    )
    assert vr is not None
    assert vr.evidence_kind == "vendor_receipt"
    assert vr.amount == 2138.53

    # Sent-mail proof: explicit completed proof -> ACCEPTED
    sp_ok = parse_sent_payment_proof(
        account="alice@example.com",
        to_header="Collections <collections@utility.example>",
        cc_header="",
        subject="Re: Invoice #800081113 - Payment Status",
        body_snippet="Hi team, I have paid Invoice #800081113 online and attached is proof of payment.\n\n> On Sep 10 utility wrote:",
        date_iso="2026-09-11T10:00:00-04:00",
        own_emails={"alice@example.com"},
    )
    assert sp_ok is not None
    assert sp_ok.evidence_kind == "sent_proof"
    assert sp_ok.invoice_ref == "800081113"

    # Sent-mail proof: asking HOW to pay or noting PARTIAL payment -> REJECTED
    assert (
        parse_sent_payment_proof(
            account="alice@example.com",
            to_header="Billing <service@restoration.example>",
            cc_header="",
            subject="Payment of invoice 2090",
            body_snippet="Hi, could you send direct debit details to pay Invoice 2090?",
            date_iso="2026-10-13T10:00:00-04:00",
            own_emails={"alice@example.com"},
        )
        is None
    )
    assert (
        parse_sent_payment_proof(
            account="alice@example.com",
            to_header="Architect <lead@acmearchitect.example>",
            cc_header="",
            subject="Re: Invoice 2502-010",
            body_snippet="I just sent a partial payment of $3,000 and will pay the remainder next week.",
            date_iso="2026-02-09T10:00:00-05:00",
            own_emails={"alice@example.com"},
        )
        is None
    )


def test_extract_invoice_fields_prefers_pdf_total_due_and_detects_offline_rail() -> None:
    pdf_text = """
    ACME ARCHITECTS INC.
    Invoice # 2502 - 018
    Date: November 9, 2026
    Terms: Due upon receipt

    Professional Services         $5,692.94
    Subtotal                      $5,692.94
    HST (13%)                       $740.08
    Total Due (CAD)               $6,433.02

    Please send Interac e-Transfer to billing@acmearchitect.example
    """
    f = extract_invoice_fields(
        subject="Invoice # 2502 - 018 : Main St Project",
        counterparty="Jane Architect <jane@acmearchitect.example>",
        body_text="Please find attached our latest invoice.",
        pdf_text=pdf_text,
        invoice_date_iso="2026-11-09T12:00:00-05:00",
    )
    assert f.invoice_number == "2502-018"
    assert f.amount_due == 6433.02
    assert f.due_upon_receipt is True
    assert f.due_date_iso == "2026-11-16"  # +7 days reminder window
    assert "billing@acmearchitect.example" in f.payment_instructions
    assert f.payment_rail_hint == "email"

    tax_f = extract_invoice_fields(
        subject="Final Tax Notice",
        counterparty="taxes@township.example",
        body_text="2026 Final Property Tax Notice: Balance due $1,840.50.",
        invoice_date_iso="2026-06-17T10:00:00-04:00",
    )
    assert tax_f.payment_rail_hint == "offline_billpay"
    assert tax_f.amount_due == 1840.50

    # Wide-column progress-billing PDF (100+ spaces from pdftotext -layout) must extract AMOUNT DUE THIS INVOICE
    wide_pdf = (
        "[PDF Attachment: Invoice_18255.pdf]\n"
        "Total Fees Earned to Date" + (" " * 90) + "$84,227.14\n"
        "Previously Invoiced" + (" " * 95) + "$80,250.06\n"
        "TOTAL FEES THIS INVOICE" + (" " * 95) + "$3,977.08\n"
        "HST on Fee (13%)" + (" " * 100) + "$517.02\n"
        "AMOUNT DUE THIS INVOICE" + (" " * 95) + "$4,494.10\n"
        "TOTAL AMOUNT DUE" + (" " * 100) + "$6,433.02\n"
    )
    prog_f = extract_invoice_fields(
        subject="Invoice # 2502 - 018 : Main St",
        counterparty="Jane Architect <jane@acmearchitect.example>",
        pdf_text=wide_pdf,
        invoice_date_iso="2026-11-09T12:00:00-05:00",
    )
    assert prog_f.amount_due == 4494.10
    assert prog_f.invoice_number == "2502-018"

    # Combined 1-to-many payment: 1 transfer of $6,433.02 settles bundled $1,938.92 + $4,494.10 invoices
    bundle_res = reconcile_invoice_ledger(
        [
            LedgerInvoice(
                account="alice@example.com",
                thread_id_hex="b1",
                vendor="Acme Architects",
                vendor_email="jane@acmearchitect.example",
                vendor_key="acmearchitect",
                counterparty_raw="Jane <jane@acmearchitect.example>",
                subject="Invoice # 2502 - 017",
                invoice_number="2502-017",
                invoice_date_iso="2026-10-05T10:00:00-04:00",
                amount_due=1938.92,
            ),
            LedgerInvoice(
                account="alice@example.com",
                thread_id_hex="b2",
                vendor="Acme Architects",
                vendor_email="jane@acmearchitect.example",
                vendor_key="acmearchitect",
                counterparty_raw="Jane <jane@acmearchitect.example>",
                subject="Invoice # 2502 - 018",
                invoice_number="2502-018",
                invoice_date_iso="2026-11-09T10:00:00-05:00",
                amount_due=4494.10,
            ),
        ],
        [
            PaymentRecord(
                account="alice@example.com",
                date_iso="2026-11-19T12:00:00-05:00",
                amount=6433.02,
                amount_str="$6,433.02",
                payee="ACME ARCHITECTS",
                rail="interac",
            )
        ],
    )
    assert all(r.status == "paid" and r.confidence == "high" for r in bundle_res)


def test_exclusive_1_to_1_ledger_allocator_prevents_double_counting_and_flags_partials() -> None:
    invoices = [
        # Inv A: $6,433.02 -> should consume the $6,433.02 transfer exclusively
        LedgerInvoice(
            account="alice@example.com",
            thread_id_hex="t1",
            vendor="Acme Architects",
            vendor_email="jane@acmearchitect.example",
            vendor_key="acmearchitect",
            counterparty_raw="Jane <jane@acmearchitect.example>",
            subject="Invoice # 2502 - 017",
            invoice_number="2502-017",
            invoice_date_iso="2026-10-05T10:00:00-04:00",
            amount_due=6433.02,
        ),
        # Inv B: $1,938.92 -> NO remaining matching transfer -> MUST stay unpaid (cannot reuse Inv A's transfer!)
        LedgerInvoice(
            account="alice@example.com",
            thread_id_hex="t2",
            vendor="Acme Architects",
            vendor_email="jane@acmearchitect.example",
            vendor_key="acmearchitect",
            counterparty_raw="Jane <jane@acmearchitect.example>",
            subject="Invoice # 2502 - 018",
            invoice_number="2502-018",
            invoice_date_iso="2026-11-09T10:00:00-05:00",
            amount_due=1938.92,
        ),
        # Inv C: $8,488.16 -> paid via exact 2-transfer split ($7,843.78 + $644.38)
        LedgerInvoice(
            account="alice@example.com",
            thread_id_hex="t3",
            vendor="Westwood Engineers",
            vendor_email="billing@westwood.example",
            vendor_key="westwood",
            counterparty_raw="Westwood <billing@westwood.example>",
            subject="Invoice 100.01",
            invoice_number="100.01",
            invoice_date_iso="2026-06-01T10:00:00-04:00",
            amount_due=8488.16,
        ),
        # Inv D: $5,400.00 -> ONLY $3,000.00 paid -> MUST flag PARTIAL ($2,400.00 remaining)
        LedgerInvoice(
            account="alice@example.com",
            thread_id_hex="t4",
            vendor="Northside Builders",
            vendor_email="ar@northsidebuilders.example",
            vendor_key="northsidebuilders",
            counterparty_raw="Northside <ar@northsidebuilders.example>",
            subject="Invoice 404",
            invoice_number="404",
            invoice_date_iso="2026-08-01T10:00:00-04:00",
            amount_due=5400.00,
        ),
        # Inv E: $683.37 -> paid via QuickBooks invoice_ref #3610
        LedgerInvoice(
            account="alice@example.com",
            thread_id_hex="t5",
            vendor="QuickMove",
            vendor_email="jp@quickmove.example",
            vendor_key="quickmove",
            counterparty_raw="Jordan <jp@quickmove.example>",
            subject="Re: Invoice #3610 remaining balance",
            invoice_number="3610",
            invoice_date_iso="2026-09-04T10:00:00-04:00",
            amount_due=683.37,
        ),
    ]

    payments = [
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-10-19T12:00:00-04:00",
            amount=6433.02,
            amount_str="$6,433.02",
            payee="ACME ARCHITECTS",
            rail="interac",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-06-05T12:00:00-04:00",
            amount=7843.78,
            amount_str="$7,843.78",
            payee="WESTWOOD ENGINEERS",
            rail="interac",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-06-09T12:00:00-04:00",
            amount=644.38,
            amount_str="$644.38",
            payee="WESTWOOD ENGINEERS",
            rail="interac",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-08-04T12:00:00-04:00",
            amount=3000.00,
            amount_str="$3,000.00",
            payee="NORTHSIDE BUILDERS",
            rail="interac",
        ),
        PaymentRecord(
            account="alice@example.com",
            date_iso="2026-09-14T12:00:00-04:00",
            amount=683.37,
            amount_str="$683.37",
            payee="QUICKMOVE INC",
            rail="quickbooks",
            evidence_kind="vendor_receipt",
            invoice_ref="3610",
        ),
    ]

    recs = reconcile_invoice_ledger(invoices, payments)
    by_thr = {r.invoice.thread_id_hex: r for r in recs}

    assert by_thr["t1"].status == "paid" and by_thr["t1"].confidence == "high"
    assert by_thr["t2"].status == "unpaid"  # t1's transfer was NOT reused!
    assert by_thr["t3"].status == "paid" and len(by_thr["t3"].matched_payments) == 2
    assert by_thr["t4"].status == "partial"
    assert by_thr["t4"].amount_paid == 3000.00
    assert by_thr["t4"].amount_remaining == 2400.00
    assert by_thr["t5"].status == "paid" and by_thr["t5"].matched_payments[0].rail == "quickbooks"


def test_manual_override_persists_across_audits_and_invoice_prompt_skips_draft(tmp_path: Path) -> None:
    cfg = AppConfig(state_db_path=str(tmp_path / "state.db"))
    store = StateStore(cfg.resolved_db_path())

    store.upsert_history_audit_item(
        run_key="obligations:5y",
        direction="you_owe_reply",
        account="alice@example.com",
        thread_id_hex="tax1",
        message_id="<tax1@township.example>",
        subject="Final Tax Notice",
        counterparty="taxes@township.example",
        date_iso="2026-06-17T10:00:00-04:00",
        last_sent_to_contact_iso="",
        gmail_url="https://mail.google.com/tax1",
        topic="finance-bills",
        priority="high",
        is_actionable=True,
        category="tax",
        reason="2026 Final Property Tax Notice due July 17 ($1,200.00).",
        suggested_angle="Confirm paid.",
        snippet="Balance due $1,200.00",
    )

    out1 = tmp_path / "ledger1.md"
    r1 = run_open_invoices_audit(
        cfg, store, years=5, fetch_pdfs=False, output_path=out1, payments_override=[]
    )
    assert r1["offline_verify_count"] == 1
    invs = store.list_invoices(status="all")
    assert len(invs) == 1
    inv_id = invs[0]["id"]

    # User marks it paid manually via online banking
    marked = store.mark_invoice_manual(inv_id, status="paid", note="Paid via TD bill pay")
    assert marked is not None and marked["status"] == "paid" and marked["manual_override"] is True

    # Re-running the audit must strictly preserve manual_override=True
    out2 = tmp_path / "ledger2.md"
    r2 = run_open_invoices_audit(
        cfg, store, years=5, fetch_pdfs=False, output_path=out2, payments_override=[]
    )
    assert r2["paid_count"] == 1
    assert r2["offline_verify_count"] == 0
    assert "Paid via TD bill pay" in out2.read_text(encoding="utf-8")

    # Verify invoice prompt uses the dedicated [INVOICE UNPAID] flow without forcing a reply draft
    prompt = build_proactive_prompt(
        ActionItem(
            source=SourceKind.EMAIL,
            account="alice@example.com",
            external_id="inv99",
            fingerprint="fp99",
            title="Acme — Invoice #99",
            summary="Invoice for $500 due",
            recommended_action="Track invoice",
            context={"invoice_fields": {"vendor": "Acme", "amount_due": 500.0}},
        ),
        item_id=99,
        cfg=cfg,
    )
    assert "[INVOICE UNPAID]" in prompt
    assert "Do NOT stage an acknowledgement reply draft" in prompt
