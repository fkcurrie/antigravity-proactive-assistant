"""Open Invoices Ledger: PDF total/metadata extraction, exclusive 1-to-1 payment allocation, and audit reporting."""

from __future__ import annotations

import contextlib
import email
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from itertools import combinations
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from proactive_assistant.config import AppConfig, EmailAccountConfig
from proactive_assistant.connectors.gmail_imap import (
    _open_imap,
    _parse_date_iso,
    _safe_close,
    discover_special_folders,
    extract_body_and_attachments,
    extract_pdf_attachments_from_message,
)
from proactive_assistant.payments import (
    _BILLING_PLATFORM_DOMAINS,
    _PAYEE_STOPWORDS,
    PaymentRecord,
    _build_invoice_payee_hints,
    _collapse_alnum,
    _parse_iso_dt,
    _payee_matches,
    collect_all_payment_confirmations,
    extract_dollar_amounts,
    extract_invoice_ref,
    is_invoice_like,
    normalize_invoice_ref,
)
from proactive_assistant.state import StateStore

log = logging.getLogger("proactive_assistant.invoices")

_CONSUMER_WEBMAIL = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.ca",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "icloud.com",
    "me.com",
    "rogers.com",
    "bell.net",
    "sympatico.ca",
}

_OFFLINE_RAIL_RE = re.compile(
    r"\b(property\s+tax|interim\s+tax|final\s+tax\s+notice|tax\s+notice|tax\s+bill|"
    r"township\s+of|municipality|parking\s+(?:inquiries|violation|ticket)|"
    r"dental|dentistry|optometr|eyecare|eye\s+care|orthodontic|tire\s+storage|"
    r"cord\s+blood)\b",
    re.IGNORECASE,
)

# Priority-1a: explicit current-invoice amount (beats cumulative progress-billing totals & aging balances)
_CURRENT_INVOICE_TOTAL_RE = re.compile(
    r"\b("
    r"amount\s+due\s+this\s+invoice|total\s+due\s+this\s+invoice|total\s+this\s+invoice|"
    r"current\s+invoice\s+total|current\s+amount\s+due|balance\s+due\s+this\s+invoice|"
    r"this\s+invoice\s+total"
    r")\b.*?(?:CA\$|US\$|CAD\s*|USD\s*|\$)?\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})\b",
    re.IGNORECASE,
)

# Priority-1b: standard labelled invoice total / balance due (searched line-by-line after collapsing wide PDF spaces)
_LABELLED_TOTAL_RE = re.compile(
    r"\b("
    r"balance\s+due|total\s+due|amount\s+due|total\s+payable|invoice\s+total|"
    r"grand\s+total|total\s+amount\s+due|net\s+payable|please\s+(?:pay|remit)|"
    r"total\s*\(?cad\)?|total\s*\(?usd\)?|"
    r"total\s+(?:incl\.?|including|with)\s+(?:hst|gst|tax)|"
    r"remaining\s+balance|overdue\s+balance|amount\s+owing|total\s+owing|"
    r"deductible\s+(?:amount|due|invoice)|total\s+balance"
    r")\b.*?(?:CA\$|US\$|CAD\s*|USD\s*|\$)?\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})\b",
    re.IGNORECASE,
)

# Carried-forward balance from a prior invoice (subtracted from cumulative Balance Due when no per-invoice total is printed)
_PRIOR_OWING_LINE_RE = re.compile(
    r"\b(?:amount\s+(?:due|owing)\s+from\s+(?:invoice|inv)|previous\s+balance|prior\s+balance\s+owing)\b"
    r".*?(?:CA\$|US\$|CAD\s*|USD\s*|\$)?\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})\b",
    re.IGNORECASE,
)

# Lines that represent cumulative contract figures, subtotals, or multi-column aging rows (NOT invoice totals)
_SKIP_TOTAL_LINE_RE = re.compile(
    r"\b(earned\s+to\s+date|previously\s+invoiced|sub[\s-]*total|prior\s+billed|"
    r"budget|over\s+30\s+days|over\s+60\s+days|over\s+90\s+days|aging\s+report|"
    r"total\s+fees\s+earned|fees\s+this\s+invoice|hst\s+on\s+fee)\b",
    re.IGNORECASE,
)

# Priority-1c: label on one line, dollar figure on the immediately following line
_LABELLED_NEXTLINE_TOTAL_RE = re.compile(
    r"\b(?:balance\s+due|total\s+due|amount\s+due|invoice\s+total|grand\s+total|total\s+payable)\b"
    r"[^\n]{0,20}\n\s*(?:CA\$|US\$|CAD\s*|USD\s*|\$)\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})\b",
    re.IGNORECASE,
)

# Priority-2: standalone single-figure "Total" line (skipping multi-column aging summaries)
_PLAIN_TOTAL_LINE_RE = re.compile(
    r"^(?!sub[\s-]*total|prior|previous|tax|hst|gst|pst|discount|payment|paid|credit|job\s+subtotal)"
    r"(?:invoice\s+|job\s+)?total\b[:\s]*(?:CA\$|US\$|CAD\s*|USD\s*|\$)\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})\s*$",
    re.IGNORECASE,
)

_DUE_DATE_RE = re.compile(
    r"\b(?:due\s+(?:date|by|on)|payment\s+due(?:\s+date)?|pay\s+by)\s*[:\-]?\s*"
    r"(\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})",
    re.IGNORECASE,
)
_NET_DAYS_RE = re.compile(r"\bnet\s+(\d{1,2})\b", re.IGNORECASE)
_DUE_UPON_RECEIPT_RE = re.compile(
    r"\b(due\s+upon\s+receipt|payable\s+upon\s+receipt|upon\s+receipt|immediate\s+payment|due\s+immediately)\b",
    re.IGNORECASE,
)

_ETRANSFER_EMAIL_RE = re.compile(
    r"(?:e-?transfer|emt)[^\n]{0,60}?([\w.+-]+@[\w.-]+\.[a-z]{2,})",
    re.IGNORECASE,
)


class ExtractedInvoiceFields(BaseModel):
    vendor: str
    vendor_email: str = ""
    vendor_key: str
    invoice_number: str = ""
    amount_due: float | None = None
    currency: str = "CAD"
    due_date_iso: str = ""
    due_upon_receipt: bool = False
    payment_instructions: str = ""
    payment_rail_hint: str = "email"  # "email" | "offline_billpay"


class LedgerInvoice(BaseModel):
    account: str
    thread_id_hex: str
    message_id: str = ""
    item_id: int | None = None
    audit_id: int | None = None
    vendor: str
    vendor_email: str = ""
    vendor_key: str
    counterparty_raw: str = ""
    subject: str
    invoice_number: str = ""
    invoice_date_iso: str
    due_date_iso: str = ""
    amount_due: float | None = None
    currency: str = "CAD"
    payment_instructions: str = ""
    payment_rail_hint: str = "email"
    body_text: str = ""
    gmail_url: str = ""
    topic: str = "finance-bills"
    conversation_id: str | None = None
    pdf_extracted: bool = False
    manual_override: bool = False
    existing_status: str = ""
    manual_note: str = ""


class ReconciledInvoice(BaseModel):
    invoice: LedgerInvoice
    status: str  # "paid" | "partial" | "unpaid" | "offline_verify" | "dismissed"
    amount_paid: float = 0.0
    amount_remaining: float | None = None
    confidence: str = ""
    reason: str = ""
    matched_payments: list[PaymentRecord] = Field(default_factory=list)


def derive_vendor_key(counterparty: str, subject: str = "") -> tuple[str, str, str]:
    """Return `(vendor_display, vendor_email, vendor_key)` from a sender string."""
    disp, addr = parseaddr(counterparty or "")
    addr_low = addr.strip().lower()
    disp_clean = disp.strip(' "\'')

    domain = addr_low.split("@")[-1] if "@" in addr_low else ""
    dom_stem = domain.split(".")[0] if domain else ""
    is_platform = any(domain.endswith(p) for p in _BILLING_PLATFORM_DOMAINS) if domain else False
    is_consumer = domain in _CONSUMER_WEBMAIL

    if is_platform and disp_clean:
        key = _collapse_alnum(disp_clean)[:28]
        return disp_clean, addr_low, key or _collapse_alnum(subject)[:24]
    if not is_consumer and not is_platform and dom_stem and dom_stem not in _PAYEE_STOPWORDS and len(dom_stem) >= 3:
        vendor_name = disp_clean or dom_stem
        return vendor_name, addr_low, _collapse_alnum(dom_stem)[:28]
    if disp_clean:
        return disp_clean, addr_low, _collapse_alnum(disp_clean)[:28]
    if addr_low:
        local = addr_low.split("@")[0]
        return addr_low, addr_low, _collapse_alnum(local)[:28]
    return subject[:40] or "Unknown Vendor", "", _collapse_alnum(subject)[:24]


def _parse_human_date(raw: str) -> str:
    txt = " ".join((raw or "").strip().split()).replace(",", "")
    if not txt:
        return ""
    for fmt in (
        "%Y-%m-%d",
        "%B %d %Y",
        "%b %d %Y",
        "%d %B %Y",
        "%d %b %Y",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%m-%d-%Y",
        "%m/%d/%y",
    ):
        try:
            dt = datetime.strptime(txt, fmt).replace(tzinfo=UTC)
            if 2018 <= dt.year <= 2035:
                return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _extract_best_total(pdf_text: str, body_text: str, subject: str) -> float | None:
    """Extract the most authoritative per-invoice total due from PDF first, then email body/subject."""
    for source_text in (pdf_text or "", f"{subject}\n{body_text or ''}"):
        if not source_text.strip():
            continue
        norm_lines = [" ".join(raw.split()) for raw in source_text.splitlines() if raw.strip()]
        norm_block = "\n".join(norm_lines)

        # 1a. Explicit per-invoice current total (e.g. "AMOUNT DUE THIS INVOICE $4,494.10")
        cur_hits: list[float] = []
        for line in norm_lines:
            if _SKIP_TOTAL_LINE_RE.search(line):
                continue
            m = _CURRENT_INVOICE_TOTAL_RE.search(line)
            if m:
                try:
                    val = round(float(m.group(2).replace(",", "")), 2)
                    if 1.0 <= val <= 500_000.0:
                        cur_hits.append(val)
                except ValueError:
                    continue
        if cur_hits:
            return cur_hits[-1]

        # 1b. Standard labelled total / balance due (line-by-line after collapsing wide PDF spaces)
        prior_carried = 0.0
        for line in norm_lines:
            mp = _PRIOR_OWING_LINE_RE.search(line)
            if mp:
                with contextlib.suppress(ValueError):
                    prior_carried = round(prior_carried + float(mp.group(1).replace(",", "")), 2)

        labelled_hits: list[float] = []
        for line in norm_lines:
            if _SKIP_TOTAL_LINE_RE.search(line) or _PRIOR_OWING_LINE_RE.search(line):
                continue
            # Ignore multi-column aging rows carrying 3+ dollar figures on one line
            if len(re.findall(r"\d[\d,]*\.\d{2}", line)) >= 3:
                continue
            m = _LABELLED_TOTAL_RE.search(line)
            if m:
                try:
                    val = round(float(m.group(2).replace(",", "")), 2)
                    if 1.0 <= val <= 500_000.0:
                        labelled_hits.append(val)
                except ValueError:
                    continue
        if labelled_hits:
            chosen_total = labelled_hits[-1]
            # If the invoice printed a carried-forward prior invoice balance and NO separate current-invoice line,
            # isolate this invoice's own charges so bundled invoices don't double-count the prior invoice.
            if prior_carried > 0.0 and chosen_total > prior_carried + 1.0:
                return round(chosen_total - prior_carried, 2)
            return chosen_total

        # 1c. Next-line labelled total
        next_hits: list[float] = []
        for m in _LABELLED_NEXTLINE_TOTAL_RE.finditer(norm_block):
            try:
                val = round(float(m.group(1).replace(",", "")), 2)
                if 1.0 <= val <= 500_000.0:
                    next_hits.append(val)
            except ValueError:
                continue
        if next_hits:
            return next_hits[-1]

        # 2. Standalone single-figure "Total" line (skipping Subtotal / Tax / multi-column Aging tables)
        plain_hits: list[float] = []
        for line in norm_lines:
            if _SKIP_TOTAL_LINE_RE.search(line):
                continue
            m = _PLAIN_TOTAL_LINE_RE.match(line)
            if m:
                try:
                    val = round(float(m.group(1).replace(",", "")), 2)
                    if 1.0 <= val <= 500_000.0:
                        plain_hits.append(val)
                except ValueError:
                    continue
        if plain_hits:
            return plain_hits[-1]

    # 3. Fallback to explicit currency amounts in subject + body (ignoring huge policy limits)
    amts = [a for a in extract_dollar_amounts(f"{subject}\n{(body_text or '')[:2500]}") if a <= 100_000.0]
    if amts:
        return amts[0]
    # 4. Last resort: largest reasonable amount in PDF
    if pdf_text:
        pdf_amts = [a for a in extract_dollar_amounts(pdf_text[:6000]) if a <= 100_000.0]
        if pdf_amts:
            return pdf_amts[0]
    return None


def _extract_payment_instructions(text: str) -> str:
    m_et = _ETRANSFER_EMAIL_RE.search(text or "")
    if m_et:
        return f"e-Transfer to {m_et.group(1).lower()}"
    low = (text or "").lower()
    methods: list[str] = []
    if "e-transfer" in low or "etransfer" in low or "interac" in low or " emt" in low:
        methods.append("Interac e-Transfer")
    if "direct deposit" in low or "eft" in low or "electronic funds" in low:
        methods.append("Direct deposit / EFT")
    if "credit card" in low or "visa" in low or "mastercard" in low or "pay online" in low:
        methods.append("Online / credit card")
    if "cheque" in low or "check" in low:
        methods.append("Cheque")
    return ", ".join(methods[:2])


def extract_invoice_fields(
    *,
    subject: str,
    counterparty: str,
    body_text: str = "",
    pdf_text: str = "",
    invoice_date_iso: str = "",
) -> ExtractedInvoiceFields:
    """Extract structured invoice metadata (invoice #, total due, due date, payment instructions, rail hint)."""
    vendor, vendor_email, vendor_key = derive_vendor_key(counterparty, subject)
    inv_num = (
        extract_invoice_ref(subject)
        or extract_invoice_ref(pdf_text[:3000])
        or extract_invoice_ref(body_text[:2000])
    )
    # Strip `.pdf` filename noise from extracted invoice numbers (e.g. from PDF attachment labels)
    inv_num = re.sub(r"\.pdf$", "", inv_num, flags=re.IGNORECASE).strip(" ._-")
    amount_due = _extract_best_total(pdf_text, body_text, subject)

    combined = f"{subject}\n{pdf_text[:4000]}\n{body_text[:2500]}"
    currency = "USD" if ("US$" in combined or "USD" in combined) and "CAD" not in combined else "CAD"

    due_date_iso = ""
    due_upon_receipt = False
    m_due = _DUE_DATE_RE.search(combined)
    if m_due:
        due_date_iso = _parse_human_date(m_due.group(1))
    if not due_date_iso:
        inv_dt = _parse_iso_dt(invoice_date_iso)
        m_net = _NET_DAYS_RE.search(combined)
        if m_net and inv_dt is not None:
            due_date_iso = (inv_dt + timedelta(days=int(m_net.group(1)))).strftime("%Y-%m-%d")
        elif _DUE_UPON_RECEIPT_RE.search(combined):
            due_upon_receipt = True
            if inv_dt is not None:
                due_date_iso = (inv_dt + timedelta(days=7)).strftime("%Y-%m-%d")

    payment_instructions = _extract_payment_instructions(combined)
    rail_hint = (
        "offline_billpay"
        if _OFFLINE_RAIL_RE.search(f"{counterparty}\n{subject}\n{body_text[:1000]}")
        else "email"
    )

    return ExtractedInvoiceFields(
        vendor=vendor,
        vendor_email=vendor_email,
        vendor_key=vendor_key,
        invoice_number=inv_num,
        amount_due=amount_due,
        currency=currency,
        due_date_iso=due_date_iso,
        due_upon_receipt=due_upon_receipt,
        payment_instructions=payment_instructions,
        payment_rail_hint=rail_hint,
    )


def _payee_compatible(inv: LedgerInvoice, p: PaymentRecord) -> bool:
    cp = inv.counterparty_raw or f"{inv.vendor} <{inv.vendor_email}>"
    inv_tokens, inv_stems = _build_invoice_payee_hints(cp, inv.subject)
    if inv.vendor_key and len(inv.vendor_key) >= 5:
        inv_stems.add(inv.vendor_key)
    return _payee_matches(p.payee, inv_tokens, inv_stems)


def _in_date_window(
    inv_dt: datetime | None,
    p_dt: datetime | None,
    *,
    allow_days_before: int = 2,
    max_days_after: int = 120,
) -> bool:
    if inv_dt is None or p_dt is None:
        return True
    if p_dt < inv_dt - timedelta(days=allow_days_before):
        return False
    return p_dt <= inv_dt + timedelta(days=max_days_after)


def reconcile_invoice_ledger(
    invoices: list[LedgerInvoice],
    payments: list[PaymentRecord],
) -> list[ReconciledInvoice]:
    """Run exclusive 1-to-1 ledger allocation across invoices and multi-rail payment records.

    Guarantees a single payment record can never falsely clear two distinct invoices,
    and explicitly flags partial payments with exact paid vs. remaining amounts.
    """
    # Respect manual overrides up front so they don't consume automated transfers
    manual_results: dict[int, ReconciledInvoice] = {}
    auto_indices: list[int] = []
    for idx, inv in enumerate(invoices):
        if inv.manual_override:
            st = inv.existing_status or "paid"
            amt_paid = (inv.amount_due or 0.0) if st == "paid" else 0.0
            amt_rem = 0.0 if st == "paid" else inv.amount_due
            manual_results[idx] = ReconciledInvoice(
                invoice=inv,
                status=st,
                amount_paid=round(amt_paid, 2),
                amount_remaining=round(amt_rem, 2) if amt_rem is not None else None,
                confidence="manual",
                reason=f"Manually marked {st}" + (f": {inv.manual_note}" if inv.manual_note else ""),
            )
        else:
            auto_indices.append(idx)

    # Sort auto invoices chronologically (oldest first) for clean FIFO 1-to-1 allocation
    auto_indices.sort(key=lambda i: invoices[i].invoice_date_iso)

    # Pre-parse payment timestamps and sort chronologically
    parsed_payments: list[tuple[int, datetime | None, PaymentRecord]] = [
        (p_idx, _parse_iso_dt(p.date_iso), p) for p_idx, p in enumerate(payments)
    ]
    parsed_payments.sort(key=lambda tup: tup[1] or datetime.min.replace(tzinfo=UTC))

    consumed: set[int] = set()
    results: dict[int, ReconciledInvoice] = dict(manual_results)

    # Precompute next invoice date per vendor_key to bound Pass 4 allocations cleanly
    vendor_dates: dict[str, list[tuple[datetime, int]]] = {}
    for idx in auto_indices:
        dt = _parse_iso_dt(invoices[idx].invoice_date_iso)
        if dt is not None and invoices[idx].vendor_key:
            vendor_dates.setdefault(invoices[idx].vendor_key, []).append((dt, idx))

    def _next_vendor_invoice_dt(inv: LedgerInvoice, cur_dt: datetime | None, cur_idx: int) -> datetime | None:
        if cur_dt is None or not inv.vendor_key:
            return None
        for other_dt, other_idx in vendor_dates.get(inv.vendor_key, []):
            if other_idx != cur_idx and other_dt > cur_dt + timedelta(days=2):
                return other_dt
        return None

    # ── Pass 1: Exact Invoice Reference Match (QuickBooks receipts, Sent remittance proofs) ──
    for idx in auto_indices:
        inv = invoices[idx]
        inv_ref_norm = normalize_invoice_ref(inv.invoice_number)
        if not inv_ref_norm:
            continue
        inv_dt = _parse_iso_dt(inv.invoice_date_iso)
        for p_idx, p_dt, p in parsed_payments:
            if p_idx in consumed:
                continue
            if not p.invoice_ref or normalize_invoice_ref(p.invoice_ref) != inv_ref_norm:
                continue
            if not _payee_compatible(inv, p):
                continue
            if not _in_date_window(inv_dt, p_dt, allow_days_before=3, max_days_after=180):
                continue
            consumed.add(p_idx)
            if inv.amount_due is not None and p.amount is not None and p.amount < inv.amount_due - 0.05:
                rem = round(inv.amount_due - p.amount, 2)
                results[idx] = ReconciledInvoice(
                    invoice=inv,
                    status="partial",
                    amount_paid=round(p.amount, 2),
                    amount_remaining=rem,
                    confidence="high",
                    reason=(
                        f"Matched {p.rail} confirmation for Invoice #{p.invoice_ref} "
                        f"({p.amount_str} of ${inv.amount_due:,.2f}; ${rem:,.2f} remaining)"
                    ),
                    matched_payments=[p],
                )
            else:
                paid_val = p.amount if p.amount is not None else (inv.amount_due or 0.0)
                amt_desc = f" ({p.amount_str})" if p.amount_str else ""
                results[idx] = ReconciledInvoice(
                    invoice=inv,
                    status="paid",
                    amount_paid=round(paid_val, 2),
                    amount_remaining=0.0,
                    confidence="high",
                    reason=(
                        f"Matched {p.rail} confirmation for Invoice #{p.invoice_ref}{amt_desc} "
                        f"to {p.payee} on {p.date_iso[:10]}"
                    ),
                    matched_payments=[p],
                )
            break

    # ── Pass 2a: Exact Single-Transfer Amount + Payee Match (±$0.05) BEFORE next vendor invoice ──
    for idx in auto_indices:
        if idx in results:
            continue
        inv = invoices[idx]
        if inv.amount_due is None:
            continue
        inv_dt = _parse_iso_dt(inv.invoice_date_iso)
        next_dt = _next_vendor_invoice_dt(inv, inv_dt, idx)
        for p_idx, p_dt, p in parsed_payments:
            if p_idx in consumed or p.amount is None or p.evidence_kind == "sent_proof":
                continue
            if not _payee_compatible(inv, p):
                continue
            if not _in_date_window(inv_dt, p_dt, allow_days_before=5, max_days_after=120):
                continue
            # Defer late transfers that arrive well after a subsequent invoice from the same vendor
            # so Pass 3b can check earlier combined transfers first!
            if next_dt is not None and p_dt is not None and p_dt > next_dt + timedelta(days=5):
                continue
            if abs(p.amount - inv.amount_due) <= 0.05:
                consumed.add(p_idx)
                results[idx] = ReconciledInvoice(
                    invoice=inv,
                    status="paid",
                    amount_paid=round(p.amount, 2),
                    amount_remaining=0.0,
                    confidence="high",
                    reason=(
                        f"Exact {p.rail} match of {p.amount_str} to {p.payee} on {p.date_iso[:10]}"
                    ),
                    matched_payments=[p],
                )
                break

    # ── Pass 3a: Exact Split-Transfer Combo (2, 3, or 4 transfers summing to 1 invoice ±$0.05) ──
    for idx in auto_indices:
        if idx in results:
            continue
        inv = invoices[idx]
        if inv.amount_due is None:
            continue
        inv_dt = _parse_iso_dt(inv.invoice_date_iso)
        cands = [
            (p_idx, p_dt, p)
            for p_idx, p_dt, p in parsed_payments
            if p_idx not in consumed
            and p.amount is not None
            and p.amount < inv.amount_due - 0.05
            and p.evidence_kind != "sent_proof"
            and _payee_compatible(inv, p)
            and _in_date_window(inv_dt, p_dt, allow_days_before=2, max_days_after=120)
        ][:14]

        matched_combo: tuple[tuple[int, datetime | None, PaymentRecord], ...] | None = None
        for r_size in (2, 3, 4):
            if len(cands) < r_size:
                continue
            for combo in combinations(cands, r_size):
                dts = [c[1] for c in combo if c[1] is not None]
                if len(dts) >= 2 and (max(dts) - min(dts)).days > 45:
                    continue
                total = round(sum(c[2].amount or 0.0 for c in combo), 2)
                if abs(total - inv.amount_due) <= 0.05:
                    matched_combo = combo
                    break
            if matched_combo is not None:
                break

        if matched_combo is not None:
            for p_idx, _, _ in matched_combo:
                consumed.add(p_idx)
            pays = [c[2] for c in matched_combo]
            total = round(sum(p.amount or 0.0 for p in pays), 2)
            parts_str = " + ".join(p.amount_str or f"${p.amount:,.2f}" for p in pays)
            results[idx] = ReconciledInvoice(
                invoice=inv,
                status="paid",
                amount_paid=total,
                amount_remaining=0.0,
                confidence="high",
                reason=(
                    f"Exact split {pays[0].rail} match ({parts_str} = ${total:,.2f}) "
                    f"to {pays[0].payee} around {pays[0].date_iso[:10]}"
                ),
                matched_payments=pays,
            )

    # ── Pass 3b: Combined Multi-Invoice Payment (1 transfer settling 2-3 bundled invoices ±$0.05) ──
    for p_idx, p_dt, p in parsed_payments:
        if p_idx in consumed or p.amount is None or p.evidence_kind == "sent_proof":
            continue
        unmatched_for_payee = [
            idx
            for idx in auto_indices
            if idx not in results
            and invoices[idx].amount_due is not None
            and invoices[idx].amount_due < p.amount - 0.05
            and _payee_compatible(invoices[idx], p)
            and _in_date_window(_parse_iso_dt(invoices[idx].invoice_date_iso), p_dt, allow_days_before=2, max_days_after=150)
        ][:12]
        matched_invs: tuple[int, ...] | None = None
        for r_size in (2, 3):
            if len(unmatched_for_payee) < r_size:
                continue
            for inv_combo in combinations(unmatched_for_payee, r_size):
                bundle_sum = round(sum(invoices[i].amount_due or 0.0 for i in inv_combo), 2)
                if abs(bundle_sum - p.amount) <= 0.05:
                    matched_invs = inv_combo
                    break
            if matched_invs is not None:
                break
        if matched_invs is not None:
            consumed.add(p_idx)
            refs = ", ".join(
                f"#{invoices[i].invoice_number}" if invoices[i].invoice_number else invoices[i].invoice_date_iso[:10]
                for i in matched_invs
            )
            for i in matched_invs:
                inv = invoices[i]
                results[i] = ReconciledInvoice(
                    invoice=inv,
                    status="paid",
                    amount_paid=round(inv.amount_due or 0.0, 2),
                    amount_remaining=0.0,
                    confidence="high",
                    reason=(
                        f"Combined {p.rail} transfer of {p.amount_str} to {p.payee} on {p.date_iso[:10]} "
                        f"settled bundled invoices ({refs})"
                    ),
                    matched_payments=[p],
                )

    # ── Pass 3c: Cross-Invoice Split Settlement (2-3 transfers settling 2 bundled invoices ±$0.05) ──
    # Handles cases where a vendor issues two invoices on the same day/month and the user pays both via 2 transfers.
    by_vendor_unmatched: dict[str, list[int]] = {}
    for idx in auto_indices:
        if idx not in results and invoices[idx].amount_due is not None and invoices[idx].vendor_key:
            by_vendor_unmatched.setdefault(invoices[idx].vendor_key, []).append(idx)
    for _vk, idx_list in by_vendor_unmatched.items():
        if len(idx_list) < 2:
            continue
        for inv_pair in combinations(idx_list[:8], 2):
            if any(i in results for i in inv_pair):
                continue
            pair_sum = round(sum(invoices[i].amount_due or 0.0 for i in inv_pair), 2)
            earliest_dt = _parse_iso_dt(invoices[inv_pair[0]].invoice_date_iso)
            pay_cands = [
                (p_idx, p_dt, p)
                for p_idx, p_dt, p in parsed_payments
                if p_idx not in consumed
                and p.amount is not None
                and p.evidence_kind != "sent_proof"
                and _payee_compatible(invoices[inv_pair[0]], p)
                and _in_date_window(earliest_dt, p_dt, allow_days_before=2, max_days_after=150)
            ][:10]
            hit_pays: tuple[tuple[int, datetime | None, PaymentRecord], ...] | None = None
            for p_combo in combinations(pay_cands, 2):
                dts = [c[1] for c in p_combo if c[1] is not None]
                if len(dts) == 2 and (max(dts) - min(dts)).days > 30:
                    continue
                if abs(round((p_combo[0][2].amount or 0.0) + (p_combo[1][2].amount or 0.0), 2) - pair_sum) <= 0.05:
                    hit_pays = p_combo
                    break
            if hit_pays is not None:
                for p_idx, _, _ in hit_pays:
                    consumed.add(p_idx)
                pays = [c[2] for c in hit_pays]
                parts_str = " + ".join(p.amount_str for p in pays)
                refs = ", ".join(
                    f"#{invoices[i].invoice_number}" if invoices[i].invoice_number else invoices[i].invoice_date_iso[:10]
                    for i in inv_pair
                )
                for i in inv_pair:
                    inv = invoices[i]
                    results[i] = ReconciledInvoice(
                        invoice=inv,
                        status="paid",
                        amount_paid=round(inv.amount_due or 0.0, 2),
                        amount_remaining=0.0,
                        confidence="high",
                        reason=(
                            f"Matched combined split {pays[0].rail} transfers ({parts_str} = ${pair_sum:,.2f}) "
                            f"settling invoices ({refs})"
                        ),
                        matched_payments=pays,
                    )

    # ── Pass 3d: Late Exact Single-Transfer Fallback (±$0.05 up to 150 days after invoice) ──
    for idx in auto_indices:
        if idx in results:
            continue
        inv = invoices[idx]
        if inv.amount_due is None:
            continue
        inv_dt = _parse_iso_dt(inv.invoice_date_iso)
        for p_idx, p_dt, p in parsed_payments:
            if p_idx in consumed or p.amount is None or p.evidence_kind == "sent_proof":
                continue
            if not _payee_compatible(inv, p):
                continue
            if not _in_date_window(inv_dt, p_dt, allow_days_before=5, max_days_after=150):
                continue
            if abs(p.amount - inv.amount_due) <= 0.05:
                consumed.add(p_idx)
                results[idx] = ReconciledInvoice(
                    invoice=inv,
                    status="paid",
                    amount_paid=round(p.amount, 2),
                    amount_remaining=0.0,
                    confidence="high",
                    reason=(
                        f"Exact {p.rail} match of {p.amount_str} to {p.payee} on {p.date_iso[:10]}"
                    ),
                    matched_payments=[p],
                )
                break

    # ── Pass 4: Greedy Partial Allocation / Unpriced Invoice Allocation ──────
    for idx in auto_indices:
        if idx in results:
            continue
        inv = invoices[idx]
        inv_dt = _parse_iso_dt(inv.invoice_date_iso)
        next_dt = _next_vendor_invoice_dt(inv, inv_dt, idx)

        eligible: list[tuple[int, datetime | None, PaymentRecord]] = []
        for p_idx, p_dt, p in parsed_payments:
            if p_idx in consumed:
                continue
            if not _payee_compatible(inv, p):
                continue
            if not _in_date_window(inv_dt, p_dt, allow_days_before=2, max_days_after=75):
                continue
            # Do not steal a payment clearly belonging to the next invoice from this same vendor
            if next_dt is not None and p_dt is not None and p_dt >= next_dt + timedelta(days=2):
                continue
            eligible.append((p_idx, p_dt, p))

        if eligible and inv.amount_due is not None:
            # Prefer real transfers/receipts with amounts over unpriced sent proofs
            chosen: list[tuple[int, datetime | None, PaymentRecord]] = []
            running = 0.0
            for tup in eligible:
                p = tup[2]
                if p.amount is not None:
                    if running + p.amount <= inv.amount_due + 0.05:
                        chosen.append(tup)
                        running = round(running + p.amount, 2)
                        if running >= inv.amount_due - 0.05:
                            break
                elif not chosen and p.evidence_kind in {"vendor_receipt", "sent_proof"}:
                    # Unpriced vendor receipt or explicit sent proof mentioning the vendor in window
                    chosen.append(tup)
                    break

            if chosen:
                for p_idx, _, _ in chosen:
                    consumed.add(p_idx)
                pays = [c[2] for c in chosen]
                if running >= inv.amount_due - 0.05:
                    results[idx] = ReconciledInvoice(
                        invoice=inv,
                        status="paid",
                        amount_paid=running,
                        amount_remaining=0.0,
                        confidence="high",
                        reason=f"Allocated ${running:,.2f} across {len(pays)} {pays[0].rail} transfer(s) to {pays[0].payee}",
                        matched_payments=pays,
                    )
                elif running > 0.0:
                    rem = round(inv.amount_due - running, 2)
                    parts_str = " + ".join(p.amount_str for p in pays if p.amount_str)
                    results[idx] = ReconciledInvoice(
                        invoice=inv,
                        status="partial",
                        amount_paid=running,
                        amount_remaining=rem,
                        confidence="medium",
                        reason=(
                            f"Partial payment matched ({parts_str} = ${running:,.2f} of ${inv.amount_due:,.2f}; "
                            f"${rem:,.2f} remaining)"
                        ),
                        matched_payments=pays,
                    )
                else:
                    # Unpriced receipt or sent proof
                    p0 = pays[0]
                    results[idx] = ReconciledInvoice(
                        invoice=inv,
                        status="paid",
                        amount_paid=inv.amount_due,
                        amount_remaining=0.0,
                        confidence="medium",
                        reason=f"Matched {p0.rail} confirmation ({p0.subject[:60]}) on {p0.date_iso[:10]}",
                        matched_payments=pays,
                    )
                continue

        if eligible and inv.amount_due is None:
            p_idx, _, p0 = eligible[0]
            consumed.add(p_idx)
            amt_desc = f" of {p0.amount_str}" if p0.amount_str else ""
            results[idx] = ReconciledInvoice(
                invoice=inv,
                status="paid",
                amount_paid=p0.amount or 0.0,
                amount_remaining=0.0,
                confidence="medium",
                reason=(
                    f"Completed {p0.rail} payment{amt_desc} to {p0.payee} on {p0.date_iso[:10]} "
                    f"(invoice total not stated; verify full settlement)"
                ),
                matched_payments=[p0],
            )
            continue

        # No matching payment found
        status = "offline_verify" if inv.payment_rail_hint == "offline_billpay" else "unpaid"
        results[idx] = ReconciledInvoice(
            invoice=inv,
            status=status,
            amount_paid=0.0,
            amount_remaining=inv.amount_due,
            confidence="",
            reason=(
                "Typically settled via online bank bill-pay or in-person tap/cheque (no email receipt expected)"
                if status == "offline_verify"
                else "No matching outgoing transfer, vendor receipt, or sent payment proof found"
            ),
        )

    return [results[i] for i in range(len(invoices))]


def _fetch_pdfs_for_threads(
    account: EmailAccountConfig,
    cfg: AppConfig,
    thread_ids_hex: list[str],
) -> dict[str, tuple[str, str, str]]:
    """Batch-fetch body text, PDF attachment text, and earliest message date on one IMAP connection."""
    if not thread_ids_hex:
        return {}
    out: dict[str, tuple[str, str, str]] = {}
    conn = _open_imap(account, cfg, timeout=45)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            return {}

        for thr_hex in thread_ids_hex:
            try:
                thr_dec = str(int(thr_hex, 16))
            except ValueError:
                continue
            typ_s, data = conn.uid("SEARCH", None, "X-GM-THRID", thr_dec)
            if typ_s != "OK" or not data or not data[0]:
                continue
            uids = data[0].decode("ascii", errors="ignore").split()
            if not uids:
                continue
            # Inspect up to the first and latest message in the thread (invoices are usually on msg 0)
            target_uids = [uids[0]] if len(uids) == 1 else [uids[0], uids[-1]]
            bodies: list[str] = []
            pdfs: list[str] = []
            first_date_iso = ""
            for pos, uid in enumerate(target_uids):
                typ_f, msg_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                if typ_f != "OK" or not msg_data:
                    continue
                raw_bytes = b""
                for part in msg_data:
                    if isinstance(part, tuple) and isinstance(part[1], bytes):
                        raw_bytes = part[1]
                        break
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                if pos == 0:
                    first_date_iso = _parse_date_iso(msg.get("Date"))
                btxt, _ = extract_body_and_attachments(msg)
                if btxt:
                    bodies.append(btxt[:4000])
                if cfg.email.extract_pdf_attachments:
                    ptxt, _ = extract_pdf_attachments_from_message(
                        msg,
                        max_pdfs=cfg.email.max_pdfs_per_message,
                        max_pdf_bytes=cfg.email.max_pdf_attachment_bytes,
                        max_chars=6000,
                    )
                    if ptxt:
                        pdfs.append(ptxt)
            out[thr_hex] = ("\n\n".join(bodies)[:6000], "\n\n".join(pdfs)[:8000], first_date_iso)
    finally:
        _safe_close(conn)
    return out


def _is_audit_row_invoice(row: dict[str, Any]) -> bool:
    subj = str(row.get("subject") or "")
    reason = str(row.get("reason") or "")
    snippet = str(row.get("snippet") or "")
    cat = str(row.get("category") or "").lower()
    direction = str(row.get("direction") or "")

    # Skip estimates/quotes/proposals/claims unless explicitly billing a balance/deductible/invoice
    if re.search(
        r"\b(quote\s+request|estimate\s+#?\d+|cost-plus\s+construction\s+proposal|estimation\s+options)\b",
        f"{subj}\n{reason}",
        re.IGNORECASE,
    ) and not re.search(
        r"\b(invoice|balance\s+due|remaining\s+balance|deductible)\b",
        f"{subj}\n{reason}",
        re.IGNORECASE,
    ):
        return False

    if direction == "waiting_on_them":
        # Only pull waiting_on_them threads that explicitly concern paying an unpaid/partial invoice
        return bool(
            re.search(
                r"\b(invoice|partial\s+payment|remaining\s+balance|direct\s+debit\s+details\s+to\s+pay|marked\s+as\s+paid)\b",
                f"{subj}\n{reason}",
                re.IGNORECASE,
            )
            and not re.search(r"\b(warranty|refund|receipt\s+for\s+payment|unique\s+number|cancelled)\b", f"{subj}\n{reason}", re.IGNORECASE)
        )

    if cat in {"financial", "insurance", "tax"}:
        # Exclude pure refund/credit/account-closure/FATCA/mortgage-rate-subsidy/receipt-request threads
        if re.search(
            r"\b(fatca|w-9|coinbase|account\s+is\s+closed|shipping\s+label|policy\s+credit|"
            r"sign\s+form|claim\s+form|line\s+of\s+credit|mortgage\s+renewal|onepath|"
            r"class\s+action|settlement\s+payment|coverage\s+review|cottage\s+claim|"
            r"claim\s+000-|fbar|sharefile|credit\s+card\s+details\s+on\s+file|"
            r"account\s+page\s+to\s+verify|cancel\s+your\s+subscription)\b",
            f"{subj}\n{reason}",
            re.IGNORECASE,
        ):
            return False
        return is_invoice_like(subj, f"{reason}\n{snippet}")

    # For property/other categories, require explicit invoice/payment signal in BOTH subject/snippet AND reason
    return is_invoice_like(subj, snippet) and is_invoice_like("", reason)


def render_open_invoices_report(
    *,
    reconciled: list[ReconciledInvoice],
    active_months: int = 18,
    payments_indexed: int = 0,
    pdf_fetched_count: int = 0,
    invoice_id_map: dict[tuple[str, str], int] | None = None,
) -> str:
    """Render a crisp British English Open Invoices Ledger report in Markdown."""
    now = datetime.now(UTC)
    now_str = now.strftime("%Y-%m-%d %H:%M UTC")
    active_cutoff = (now - timedelta(days=active_months * 30)).isoformat()
    id_map = invoice_id_map or {}

    active_open = [
        r for r in reconciled if r.status in {"unpaid", "partial"} and r.invoice.invoice_date_iso >= active_cutoff
    ]
    offline_items = [r for r in reconciled if r.status == "offline_verify"]
    older_open = [
        r for r in reconciled if r.status in {"unpaid", "partial"} and r.invoice.invoice_date_iso < active_cutoff
    ]
    paid_items = [r for r in reconciled if r.status == "paid"]

    # Sort newest first inside each bucket (partials pinned at top of active_open)
    active_open.sort(key=lambda r: (0 if r.status == "partial" else 1, r.invoice.invoice_date_iso), reverse=False)
    active_open.sort(key=lambda r: r.invoice.invoice_date_iso, reverse=True)
    active_open.sort(key=lambda r: 0 if r.status == "partial" else 1)
    offline_items.sort(key=lambda r: r.invoice.invoice_date_iso, reverse=True)
    older_open.sort(key=lambda r: r.invoice.invoice_date_iso, reverse=True)
    paid_items.sort(key=lambda r: r.invoice.invoice_date_iso, reverse=True)

    active_total_known = sum(
        (r.amount_remaining if r.amount_remaining is not None else (r.invoice.amount_due or 0.0))
        for r in active_open
    )

    lines: list[str] = [
        "# Open Invoices Ledger & Payment Reconciliation",
        "",
        f"- **Generated**: {now_str}",
        f"- **Payment proofs indexed**: {payments_indexed} (outgoing transfers + vendor receipts + Sent proofs)",
        f"- **Invoice PDFs inspected**: {pdf_fetched_count}",
        f"- **Summary**: **{len(active_open)}** Active Open / Partial (last {active_months}m, known remaining: **${active_total_known:,.2f}**) · "
        f"**{len(offline_items)}** Offline / Bank Bill-Pay to Verify · "
        f"**{len(older_open)}** Older Unverified (>{active_months}m) · "
        f"**{len(paid_items)}** Verified Paid",
        "",
    ]

    def _fmt_money(val: float | None) -> str:
        return f"${val:,.2f}" if val is not None else "—"

    def _inv_id(r: ReconciledInvoice) -> str:
        iid = id_map.get((r.invoice.account, r.invoice.thread_id_hex))
        return f"`#{iid}`" if iid else "—"

    lines.append(f"## 1. Active Open & Partial Invoices — Last {active_months} Months ({len(active_open)})")
    lines.append("")
    if not active_open:
        lines.extend(["*No active unpaid or partial invoices found.*", ""])
    else:
        lines.extend(
            [
                "| Ledger # | Date | Vendor & Invoice | Status | Total Due | Paid | Remaining | Payment / Notes |",
                "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
            ]
        )
        for r in active_open:
            inv = r.invoice
            ref = f" (`#{inv.invoice_number}`)" if inv.invoice_number else ""
            link_label = f"{inv.vendor[:32]}{ref}".replace("|", "/")
            link = f"[{link_label}]({inv.gmail_url})" if inv.gmail_url else link_label
            st_badge = "**PARTIAL**" if r.status == "partial" else "**UNPAID**"
            note_parts = []
            if inv.due_date_iso:
                note_parts.append(f"Due `{inv.due_date_iso}`")
            if inv.payment_instructions:
                note_parts.append(inv.payment_instructions)
            if r.status == "partial" and r.reason:
                note_parts.append(r.reason)
            note = " · ".join(note_parts).replace("|", "/") or "No payment proof found"
            lines.append(
                f"| {_inv_id(r)} | `{inv.invoice_date_iso[:10]}` | {link} | {st_badge} | "
                f"{_fmt_money(inv.amount_due)} | {_fmt_money(r.amount_paid if r.amount_paid else None)} | "
                f"{_fmt_money(r.amount_remaining)} | {note} |"
            )
        lines.append("")

    lines.append(f"## 2. Verify in Bank / Card — Offline Payment Rails ({len(offline_items)})")
    lines.append("")
    if not offline_items:
        lines.extend(["*No offline-rail bills pending verification.*", ""])
    else:
        lines.extend(
            [
                "These bills (e.g. municipal property taxes, dental/optometry clinics, auto service) are normally paid via online bank bill-pay, tap, or cheque without email transfer confirmations:",
                "",
                "| Ledger # | Date | Vendor & Subject | Total Due | Clear Once Verified |",
                "| --- | --- | --- | ---: | --- |",
            ]
        )
        for r in offline_items:
            inv = r.invoice
            iid = id_map.get((inv.account, inv.thread_id_hex))
            label = f"{inv.vendor[:28]} — {inv.subject[:42]}".replace("|", "/")
            link = f"[{label}]({inv.gmail_url})" if inv.gmail_url else label
            cmd_hint = f"`invoice-mark-paid {iid}`" if iid else "—"
            lines.append(
                f"| {_inv_id(r)} | `{inv.invoice_date_iso[:10]}` | {link} | {_fmt_money(inv.amount_due)} | {cmd_hint} |"
            )
        lines.append("")

    if older_open:
        lines.append(f"## 3. Older Unverified Invoices (>{active_months} Months) ({len(older_open)})")
        lines.append("")
        lines.extend(
            [
                "| Ledger # | Date | Vendor & Invoice | Status | Total Due | Remaining | Notes |",
                "| --- | --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for r in older_open:
            inv = r.invoice
            ref = f" (`#{inv.invoice_number}`)" if inv.invoice_number else ""
            label = f"{inv.vendor[:30]}{ref} — {inv.subject[:35]}".replace("|", "/")
            link = f"[{label}]({inv.gmail_url})" if inv.gmail_url else label
            lines.append(
                f"| {_inv_id(r)} | `{inv.invoice_date_iso[:10]}` | {link} | {r.status.upper()} | "
                f"{_fmt_money(inv.amount_due)} | {_fmt_money(r.amount_remaining)} | {r.reason.replace('|', '/')} |"
            )
        lines.append("")

    lines.append(f"## 4. Verified Paid — 1-to-1 Reconciled ({len(paid_items)})")
    lines.append("")
    if not paid_items:
        lines.extend(["*No verified paid invoices matched yet.*", ""])
    else:
        lines.extend(
            [
                "| Ledger # | Invoice Date | Vendor & Invoice | Total Due | Matched Payment | Proof |",
                "| --- | --- | --- | ---: | --- | --- |",
            ]
        )
        for r in paid_items:
            inv = r.invoice
            ref = f" (`#{inv.invoice_number}`)" if inv.invoice_number else ""
            label = f"{inv.vendor[:28]}{ref}".replace("|", "/")
            link = f"[{label}]({inv.gmail_url})" if inv.gmail_url else label
            proof_links = ", ".join(
                f"[{p.date_iso[:10]} {p.amount_str or p.rail}]({p.gmail_url})"
                if p.gmail_url
                else f"{p.date_iso[:10]} {p.amount_str or p.rail}"
                for p in r.matched_payments
            )
            conf = f"`[{(r.confidence or 'medium').upper()}]` "
            lines.append(
                f"| {_inv_id(r)} | `{inv.invoice_date_iso[:10]}` | {link} | {_fmt_money(inv.amount_due)} | "
                f"{conf}{r.reason.replace('|', '/')} | {proof_links or 'Manual'} |"
            )
        lines.append("")

    lines.extend(
        [
            "---",
            "## Managing Your Open Invoices Ledger",
            "",
            "- To permanently mark an offline-paid or verified invoice as settled (survives all future scans):",
            "  ```bash",
            '  proactive-assistant invoice-mark-paid <LEDGER_ID> --note "Paid via online banking"',
            "  ```",
            "- To view open/partial invoices anytime in Antigravity chat, run `/proactive-invoices` or `/proactive-inbox`.",
        ]
    )
    return "\n".join(lines) + "\n"


def run_open_invoices_audit(
    cfg: AppConfig,
    store: StateStore,
    *,
    years: int = 5,
    active_months: int = 18,
    focus: str = "obligations",
    fetch_pdfs: bool = True,
    refresh_pdfs: bool = False,
    output_path: Path | None = None,
    payments_override: list[PaymentRecord] | None = None,
) -> dict[str, Any]:
    """Build/refresh the persistent Open Invoices Ledger with PDF total extraction and 1-to-1 reconciliation."""
    run_key = f"{focus}:{years}y"
    audit_rows = store.list_history_audit_items(run_key, actionable_only=True, limit=500)
    existing_by_key = {
        (r["account"], r["thread_id_hex"]): r for r in store.list_invoices(status="all", limit=500)
    }

    # 1. Gather unique invoice candidates from audit DB + active queue items + existing ledger
    raw_candidates: dict[tuple[str, str], dict[str, Any]] = {}
    for row in audit_rows:
        if not _is_audit_row_invoice(row):
            continue
        k = (str(row["account"]), str(row["thread_id_hex"]))
        raw_candidates[k] = {
            "account": str(row["account"]),
            "thread_id_hex": str(row["thread_id_hex"]),
            "message_id": str(row.get("message_id") or ""),
            "audit_id": int(row["id"]),
            "item_id": None,
            "counterparty": str(row.get("counterparty") or ""),
            "subject": str(row.get("subject") or ""),
            "date_iso": str(row.get("date_iso") or ""),
            "body_text": f"{row.get('reason', '')}\n{row.get('snippet', '')}",
            "gmail_url": str(row.get("gmail_url") or ""),
            "topic": str(row.get("topic") or "finance-bills"),
            "conversation_id": None,
        }

    for it in store.list_items(status="all", source="email", limit=200):
        ctx = it.get("context") or {}
        if bool(ctx.get("followup_mode", False)):
            continue
        subj = str(ctx.get("subject") or it.get("title") or "")
        body = f"{ctx.get('body_preview', '')}\n{ctx.get('pdf_attachments_text', '')}"
        if not is_invoice_like(subj, body):
            continue
        k = (str(it["account"]), str(it["external_id"]))
        if k in raw_candidates:
            raw_candidates[k]["item_id"] = int(it["id"])
            raw_candidates[k]["conversation_id"] = it.get("conversation_id")
            if ctx.get("pdf_attachments_text"):
                raw_candidates[k]["pdf_text"] = str(ctx.get("pdf_attachments_text"))
        else:
            raw_candidates[k] = {
                "account": str(it["account"]),
                "thread_id_hex": str(it["external_id"]),
                "message_id": str(ctx.get("latest_message_id") or ""),
                "audit_id": None,
                "item_id": int(it["id"]),
                "counterparty": f"{ctx.get('sender', '')} <{ctx.get('sender_email', '')}>".strip(),
                "subject": subj,
                "date_iso": str(ctx.get("date_iso") or it.get("created_at") or ""),
                "body_text": str(ctx.get("body_preview") or ""),
                "pdf_text": str(ctx.get("pdf_attachments_text") or ""),
                "gmail_url": str(it.get("url") or ""),
                "topic": str(it.get("topic") or "finance-bills"),
                "conversation_id": it.get("conversation_id"),
            }

    # 2. Fetch PDFs & full bodies for any invoice threads not yet cached in SQLite
    errors: list[str] = []
    pdf_fetched = 0
    if fetch_pdfs and raw_candidates:
        by_acc: dict[str, list[str]] = {}
        for (acc_email, thr_hex), rec in raw_candidates.items():
            ex = existing_by_key.get((acc_email, thr_hex))
            already_pdf = (
                not refresh_pdfs
                and bool(ex and ex.get("pdf_extracted") and ex.get("amount_due") is not None)
            )
            if not already_pdf and (refresh_pdfs or not rec.get("pdf_text")):
                by_acc.setdefault(acc_email.lower(), []).append(thr_hex)

        acc_map = {a.email.lower(): a for a in cfg.email.accounts if a.enabled}
        for acc_low, thr_list in by_acc.items():
            acc = acc_map.get(acc_low)
            if acc is None:
                continue
            try:
                fetched = _fetch_pdfs_for_threads(acc, cfg, thr_list)
                for thr_hex, (btxt, ptxt, first_dt) in fetched.items():
                    key = (acc.email, thr_hex)
                    if key in raw_candidates:
                        if first_dt and (not raw_candidates[key]["date_iso"] or first_dt < raw_candidates[key]["date_iso"]):
                            raw_candidates[key]["date_iso"] = first_dt
                        if btxt:
                            raw_candidates[key]["body_text"] = f"{raw_candidates[key]['body_text']}\n{btxt}"
                        if ptxt:
                            raw_candidates[key]["pdf_text"] = ptxt
                            pdf_fetched += 1
                        raw_candidates[key]["pdf_checked"] = True
            except Exception as exc:
                errors.append(f"invoice_pdfs[{acc.email}]: {type(exc).__name__}: {exc}")

    # 3. Extract structured fields & deduplicate duplicate threads for the exact same invoice number
    preferred = (
        getattr(cfg, "default_draft_account", lambda: cfg.email.draft_account)()
        if callable(getattr(cfg, "default_draft_account", None))
        else cfg.email.draft_account
    ).lower()
    ordered_keys = sorted(
        raw_candidates.keys(),
        key=lambda k: (0 if k[0].lower() == preferred else 1, raw_candidates[k]["date_iso"]),
    )

    ledger_invoices: list[LedgerInvoice] = []
    seen_vendor_invnum: set[tuple[str, str]] = set()
    seen_amount_window: list[tuple[float, datetime | None, str, str]] = []
    for key in ordered_keys:
        c = raw_candidates[key]
        ex = existing_by_key.get(key)
        fields = extract_invoice_fields(
            subject=c["subject"],
            counterparty=c["counterparty"],
            body_text=c.get("body_text", ""),
            pdf_text=c.get("pdf_text", ""),
            invoice_date_iso=c["date_iso"],
        )
        # Reuse cached SQLite amount/number if PDF wasn't re-fetched this run
        if fields.amount_due is None and ex and ex.get("amount_due") is not None:
            fields.amount_due = float(ex["amount_due"])
        if not fields.invoice_number and ex and ex.get("invoice_number"):
            fields.invoice_number = str(ex["invoice_number"])
        if not fields.due_date_iso and ex and ex.get("due_date_iso"):
            fields.due_date_iso = str(ex["due_date_iso"])
        if not fields.payment_instructions and ex and ex.get("payment_instructions"):
            fields.payment_instructions = str(ex["payment_instructions"])

        inv_ref_norm = normalize_invoice_ref(fields.invoice_number)
        if inv_ref_norm and fields.vendor_key:
            vk_ref = (fields.vendor_key, inv_ref_norm)
            if vk_ref in seen_vendor_invnum:
                continue
            seen_vendor_invnum.add(vk_ref)
        # Collapse forwarded/secondary threads for the exact same invoice amount + date window + ref/topic
        # (e.g. builder forwarding a vendor's $50,850 invoice vs. direct email to that vendor, or utility collections copy)
        c_dt = _parse_iso_dt(c["date_iso"])
        if fields.amount_due is not None and fields.amount_due >= 50.0:
            is_dup_amt = False
            for prev_amt, prev_dt, prev_ref, prev_subj in seen_amount_window:
                if abs(prev_amt - fields.amount_due) > 0.05:
                    continue
                if prev_dt and c_dt and abs((c_dt - prev_dt).days) > 14:
                    continue
                if (inv_ref_norm and prev_ref and inv_ref_norm == prev_ref) or (
                    bool(set(re.findall(r"[a-z]{5,}", prev_subj.lower())) & set(re.findall(r"[a-z]{5,}", c["subject"].lower())))
                ):
                    is_dup_amt = True
                    break
            if is_dup_amt:
                continue
            seen_amount_window.append((fields.amount_due, c_dt, inv_ref_norm, c["subject"]))

        ledger_invoices.append(
            LedgerInvoice(
                account=c["account"],
                thread_id_hex=c["thread_id_hex"],
                message_id=c["message_id"],
                item_id=c["item_id"],
                audit_id=c["audit_id"],
                vendor=fields.vendor,
                vendor_email=fields.vendor_email,
                vendor_key=fields.vendor_key,
                counterparty_raw=c["counterparty"],
                subject=c["subject"],
                invoice_number=fields.invoice_number,
                invoice_date_iso=c["date_iso"],
                due_date_iso=fields.due_date_iso,
                amount_due=fields.amount_due,
                currency=fields.currency,
                payment_instructions=fields.payment_instructions,
                payment_rail_hint=fields.payment_rail_hint,
                body_text=c.get("body_text", "")[:2500],
                gmail_url=c["gmail_url"],
                topic=c["topic"],
                conversation_id=c["conversation_id"],
                pdf_extracted=bool(c.get("pdf_text") or c.get("pdf_checked") or (ex and ex.get("pdf_extracted"))),
                manual_override=bool(ex and ex.get("manual_override")),
                existing_status=str(ex.get("status") or "") if ex else "",
                manual_note=str(ex.get("manual_note") or "") if ex else "",
            )
        )

    # 4. Collect all 3 email payment rails & run exclusive 1-to-1 reconciliation
    if payments_override is not None:
        payments = list(payments_override)
    else:
        payments, pay_errs = collect_all_payment_confirmations(
            cfg,
            lookback=f"{years}y",
            max_messages_per_account=600,
            include_sent_proofs=True,
        )
        errors.extend(pay_errs)

    reconciled = reconcile_invoice_ledger(ledger_invoices, payments)

    # 5. Persist every reconciled invoice into SQLite (preserving manual overrides)
    id_map: dict[tuple[str, str], int] = {}
    for rec in reconciled:
        inv = rec.invoice
        proof_dicts = [
            {
                "date": p.date_iso[:10],
                "amount": p.amount_str,
                "payee": p.payee,
                "rail": p.rail,
                "evidence_kind": p.evidence_kind,
                "invoice_ref": p.invoice_ref,
                "gmail_url": p.gmail_url,
            }
            for p in rec.matched_payments
        ]
        iid = store.upsert_invoice(
            account=inv.account,
            thread_id_hex=inv.thread_id_hex,
            message_id=inv.message_id,
            item_id=inv.item_id,
            audit_id=inv.audit_id,
            vendor=inv.vendor,
            vendor_email=inv.vendor_email,
            vendor_key=inv.vendor_key,
            subject=inv.subject,
            invoice_number=inv.invoice_number,
            invoice_date_iso=inv.invoice_date_iso,
            due_date_iso=inv.due_date_iso,
            amount_due=inv.amount_due,
            currency=inv.currency,
            payment_instructions=inv.payment_instructions,
            payment_rail_hint=inv.payment_rail_hint,
            status=rec.status,
            amount_paid=rec.amount_paid,
            amount_remaining=rec.amount_remaining,
            match_confidence=rec.confidence,
            match_reason=rec.reason,
            proof=proof_dicts,
            gmail_url=inv.gmail_url,
            topic=inv.topic,
            conversation_id=inv.conversation_id,
            pdf_extracted=inv.pdf_extracted,
        )
        id_map[(inv.account, inv.thread_id_hex)] = iid

    report_md = render_open_invoices_report(
        reconciled=reconciled,
        active_months=active_months,
        payments_indexed=len(payments),
        pdf_fetched_count=pdf_fetched,
        invoice_id_map=id_map,
    )

    if output_path is None:
        reports_dir = cfg.resolved_db_path().parent / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d")
        output_path = reports_dir / f"open_invoices_ledger_{stamp}.md"
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(report_md, encoding="utf-8")

    active_cutoff = (datetime.now(UTC) - timedelta(days=active_months * 30)).isoformat()
    active_open = [
        r for r in reconciled if r.status in {"unpaid", "partial"} and r.invoice.invoice_date_iso >= active_cutoff
    ]
    return {
        "report_path": str(output_path),
        "total_invoices": len(reconciled),
        "payments_indexed": len(payments),
        "pdfs_extracted": pdf_fetched,
        "active_open_count": len(active_open),
        "partial_count": sum(1 for r in reconciled if r.status == "partial"),
        "unpaid_count": sum(1 for r in reconciled if r.status == "unpaid"),
        "offline_verify_count": sum(1 for r in reconciled if r.status == "offline_verify"),
        "paid_count": sum(1 for r in reconciled if r.status == "paid"),
        "errors": errors,
    }
