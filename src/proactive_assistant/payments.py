"""Multi-rail payment & money-transfer confirmation indexer and invoice reconciliation.

Supports Interac e-Transfer, PayPal, Wise, Zelle, Venmo, Square/Stripe receipts, and
bank bill-payment confirmations across read-only Gmail IMAP (BODY.PEEK only).
Detects both single transfers and split-day transfers (e.g. daily Interac e-Transfer caps).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses, parseaddr
from typing import Any

from pydantic import BaseModel, Field

from proactive_assistant.config import AppConfig, EmailAccountConfig
from proactive_assistant.connectors.gmail_imap import (
    THRID_RE,
    UID_RE,
    _open_imap,
    _parse_date_iso,
    _safe_close,
    decode_mime_header,
    discover_special_folders,
    gmail_thread_url,
)
from proactive_assistant.history_audit import (
    _chunked,
    _fetch_body_previews_batch,
    _fetch_headers_batch,
    _imap_search_uids,
)

log = logging.getLogger("proactive_assistant.payments")

PRIMARY_TRANSFER_QUERY_BASE = (
    "(from:payments.interac.ca OR from:wise.com OR from:zellepay.com OR from:venmo.com "
    "OR from:notification.intuit.com OR subject:e-Transfer "
    "OR subject:(Bill payment) OR subject:(wire transfer) OR subject:(You sent payment))"
)

SECONDARY_RECEIPT_QUERY_BASE = (
    "(from:paypal.com OR from:intl.paypal.com OR from:messaging.squareup.com OR from:stripe.com "
    "OR subject:(Receipt Payment) OR subject:(Payment confirmation) "
    "OR subject:(Payment Receipt) OR subject:(Paid Invoice) OR subject:(Thank you for your payment))"
)

PAYMENT_CONFIRMATION_QUERY_BASE = f"({PRIMARY_TRANSFER_QUERY_BASE} OR {SECONDARY_RECEIPT_QUERY_BASE})"

SENT_PAYMENT_PROOF_QUERY_BASE = (
    "in:sent -in:drafts -in:chats "
    "(subject:paid OR subject:remittance OR subject:(proof payment) "
    "OR subject:e-transfer OR subject:etransfer OR subject:invoice "
    "OR (proof payment) OR remittance OR (e-transfer sent) OR (payment sent))"
)

INVOICE_SIGNAL_RE = re.compile(
    r"\b(invoice|inv\s*#|balance\s+due|amount\s+due|total\s+due|payment\s+due|"
    r"past\s+due|overdue|deductible|remit\s+payment|missed\s+(?:CA\$|US\$|\$)?[\d,.]*\s*payment|"
    r"statement\s+of\s+account|outstanding\s+balance|final\s+balance|"
    r"due\s+upon\s+receipt|e-?transfer|direct\s+deposit|tax\s+notice|tax\s+bill|road\s+fees?)\b",
    re.IGNORECASE,
)

NON_OUTGOING_PAYMENT_RE = re.compile(
    r"\b(expired|declined|cancell?ed|failed|returned|rejected|"
    r"request\s+for\s+money|sent\s+you\s+\$|you['’]ve\s+received|"
    r"you\s+received|has\s+sent\s+you|payment\s+requested|"
    r"overdue|past\s+due|your\s+payment\s+is\s+due|follow\s*up|"
    r"reminder:|open\s+invoice|invoice\s+waiting|unpaid|missed\s+payment)\b",
    re.IGNORECASE,
)

DOLLAR_AMOUNT_RE = re.compile(
    r"(?:CA\$|US\$|CAD\s*|USD\s*|\$)\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)

INVOICE_REF_RE = re.compile(
    r"\b(?:invoice|inv\.?)\b\s*(?:#|no\.?|number)?\s*[:#]?\s*"
    r"([A-Z0-9]{2,}(?:\s*-\s*\d[A-Z0-9]*|[._\-/][A-Z0-9]+)*)\b",
    re.IGNORECASE,
)

# Interac e-Transfer outgoing patterns:
#   "Interac e-Transfer: Your $1,938.92 transfer to ACME ARCHITECTS has been successfully deposited"
#   "Interac e-Transfer: Your transfer of $1,000.00 to NORTHSIDE RESTORATION has been deposited"
#   "Interac e-Transfer: ACME ARCHITECTS has accepted your transfer of $1,938.92"
_INTERAC_YOUR_TO_RE = re.compile(
    r"your\s+(?:transfer\s+of\s+)?\$?([\d,]+(?:\.\d{2})?)\s+(?:transfer\s+)?to\s+(.+?)\s+"
    r"(?:has\s+been|was|is\s+being|will\s+be)",
    re.IGNORECASE,
)
_INTERAC_ACCEPTED_RE = re.compile(
    r"(?:interac\s+e-?transfer:\s*)?(.+?)\s+has\s+accepted\s+your\s+transfer\s+of\s+\$?([\d,]+(?:\.\d{2})?)",
    re.IGNORECASE,
)
# Generic outgoing payment confirmation patterns:
#   "Receipt for Your Payment to Acme Plumbing"
#   "You sent $250.00 to Acme Plumbing"
#   "Your payment of $500.00 to Acme Plumbing"
_GENERIC_SENT_TO_RE = re.compile(
    r"(?:you\s+sent|you\s+paid|your\s+(?:bill\s+)?payment\s+of|transfer\s+of)\s+"
    r"(?:a\s+payment\s+of\s+)?(?:CA\$|US\$|\$)?([\d,]+(?:\.\d{2})?)\s+to\s+([A-Za-z0-9 &.,'/\-]{2,60})",
    re.IGNORECASE,
)
_RECEIPT_PAYMENT_TO_RE = re.compile(
    r"receipt\s+for\s+your\s+payment\s+to\s+([A-Za-z0-9 &.,'/\-]{2,60})",
    re.IGNORECASE,
)
# Vendor payment receipt patterns:
#   "Payment confirmation: Invoice #3610-(QUICKMOVE INC.)"
#   "Payment Receipt from QUICKMOVE INC."
#   "Paid Invoice from Northside Plumbing Inc"
#   "Receipt from Acme Dental" / "Your receipt from Acme"
_QB_CONFIRM_RE = re.compile(
    r"payment\s+confirmation:\s*(?:invoice\s*#?\s*([A-Z0-9._\-]+)\s*[-–—]?\s*)?\(([^)]{2,60})\)",
    re.IGNORECASE,
)
_VENDOR_RECEIPT_FROM_RE = re.compile(
    r"(?:payment\s+receipt|paid\s+invoice|your\s+receipt|receipt|payment\s+confirmation)\s+from\s+([A-Za-z0-9 &.,'/\-]{2,60})",
    re.IGNORECASE,
)
_THANK_YOU_PAYMENT_RE = re.compile(
    r"\b(?:thank\s+you\s+for\s+your\s+payment|payment\s+(?:has\s+been\s+)?received|"
    r"received\s+your\s+(?:payment|e-?transfer)|paid\s+in\s+full)\b",
    re.IGNORECASE,
)

# Sent-mail proof patterns (strictly completed actions; explicitly excludes questions/promises/partials)
_SENT_PROOF_POS_RE = re.compile(
    r"\b(?:i(?:'ve|\s+have)?\s+paid|we(?:'ve|\s+have)?\s+paid|just\s+paid|"
    r"paid\s+(?:via|by|online|this|today|yesterday|in\s+full|invoice)|"
    r"payment\s+(?:has\s+been\s+)?(?:sent|made|completed|submitted)|"
    r"(?:sent|submitted)\s+(?:the\s+|an?\s+)?(?:e-?transfer|payment|eft|wire|remittance|proof\s+of\s+payment)|"
    r"e-?transfer\s+(?:has\s+been\s+)?sent|"
    r"attached\s+(?:is|please\s+find)\s+(?:the\s+)?(?:proof\s+of\s+payment|payment\s+confirmation|remittance))\b",
    re.IGNORECASE,
)
_SENT_PROOF_NEG_RE = re.compile(
    r"\b(?:will\s+pay|going\s+to\s+pay|plan\s+to\s+pay|how\s+(?:do\s+i|to|can\s+i)\s+pay|"
    r"can\s+i\s+pay|details\s+to\s+pay|direct\s+debit\s+details|direct\s+deposit\s+details|"
    r"partial\s+payment|remaining\s+balance|remainder|send\s+the\s+rest|balance\s+later|"
    r"haven['’]t\s+paid|not\s+paid|did\s+not\s+pay|need\s+to\s+pay|duplicate\s+charge|dispute)\b",
    re.IGNORECASE,
)

_PAYEE_STOPWORDS = {
    "inc",
    "ltd",
    "llc",
    "corp",
    "corporation",
    "limited",
    "company",
    "co",
    "the",
    "and",
    "for",
    "from",
    "your",
    "with",
    "invoice",
    "payment",
    "payments",
    "billing",
    "accounts",
    "account",
    "service",
    "services",
    "info",
    "mail",
    "email",
    "gmail",
    "yahoo",
    "hotmail",
    "outlook",
    "icloud",
    "live",
    "com",
    "org",
    "net",
    "ca",
    "gov",
    "toronto",
    "ontario",
    "canada",
    "office",
    "team",
    "group",
    "studio",
    "solutions",
    "management",
    "support",
    "noreply",
    "notifications",
    "customer",
    "care",
    "client",
    "bank",
    "trust",
    "montreal",
    "interac",
    "transfer",
    "receipt",
    "order",
    "claim",
    "policy",
    "notice",
    "final",
    "update",
    "due",
    "balance",
    "missed",
    "follow",
    "re",
    "fwd",
    # Generic trade, property, and correspondence words that must not cause cross-vendor false matches
    "electric",
    "electrical",
    "electricity",
    "plumbing",
    "roofing",
    "construction",
    "engineering",
    "structural",
    "architect",
    "architects",
    "cottage",
    "association",
    "insurance",
    "building",
    "property",
    "dental",
    "clinic",
    "centre",
    "center",
    "restoration",
    "moving",
    "hydro",
    "power",
    "meter",
    "tree",
    "trees",
    "drive",
    "avenue",
    "street",
    "road",
    "lake",
    "lane",
    "court",
    "quote",
    "estimate",
    "proposal",
    "contract",
    "window",
    "windows",
    "door",
    "doors",
    "repair",
    "maintenance",
    "meeting",
    "report",
    "field",
    "permit",
    "survey",
    "surveying",
    "heating",
    "professional",
    "general",
    "annual",
}

_BILLING_PLATFORM_DOMAINS = {
    "intuit.com",
    "squareup.com",
    "waveapps.com",
    "xero.com",
    "stripe.com",
    "freshbooks.com",
    "quickbooks.com",
    "paypal.com",
    "bill.com",
    "jobber.com",
    "honeybook.com",
}


class PaymentRecord(BaseModel):
    account: str
    thread_id_hex: str = ""
    gmail_url: str = ""
    date_iso: str
    amount: float | None = None
    amount_str: str = ""
    payee: str
    rail: str = "transfer"
    evidence_kind: str = "transfer"  # "transfer" | "vendor_receipt" | "sent_proof"
    invoice_ref: str = ""
    subject: str = ""


class PaymentMatch(BaseModel):
    confidence: str  # "high" (invoice_ref / exact_amount / split_amount) | "medium" (payee_after_invoice)
    reason: str
    total_paid: float | None = None
    payments: list[PaymentRecord] = Field(default_factory=list)


def normalize_invoice_ref(raw: str) -> str:
    """Normalise an invoice number for exact comparison (e.g. '2502 - 018' -> '2502018')."""
    cleaned = re.sub(r"[^a-z0-9]", "", (raw or "").lower())
    return cleaned if len(cleaned) >= 3 and any(ch.isdigit() for ch in cleaned) else ""


def extract_invoice_ref(text: str) -> str:
    """Extract a clean human-readable invoice reference number from text."""
    for m in INVOICE_REF_RE.finditer(text or ""):
        cand = re.sub(r"\s*-\s*", "-", " ".join(m.group(1).split())).strip(" .,-:#/")
        # Must contain at least one digit and not just be a year like 2025/2026 alone
        if any(ch.isdigit() for ch in cand) and len(re.sub(r"[^A-Za-z0-9]", "", cand)) >= 3:
            if re.fullmatch(r"20\d{2}", cand):
                continue
            return cand[:32]
    return ""


def is_invoice_like(subject: str, text: str = "") -> bool:
    """Return True if an email subject/body/PDF looks like an invoice, bill, or balance due."""
    return bool(INVOICE_SIGNAL_RE.search(f"{subject}\n{text[:2500]}"))


def extract_dollar_amounts(text: str) -> list[float]:
    """Extract plausible dollar amounts from invoice subject, body, or PDF text."""
    seen: set[float] = set()
    amounts: list[float] = []
    for m in DOLLAR_AMOUNT_RE.finditer(text or ""):
        raw = m.group(1).replace(",", "")
        try:
            val = round(float(raw), 2)
        except ValueError:
            continue
        if 1.0 <= val <= 5_000_000.0 and val not in seen:
            seen.add(val)
            amounts.append(val)
    amounts.sort(reverse=True)
    return amounts


def _parse_amount(raw: str) -> tuple[float | None, str]:
    try:
        val = round(float(raw.replace(",", "")), 2)
        return val, f"${val:,.2f}"
    except ValueError:
        return None, ""


def _detect_rail(sender_low: str, subject_low: str) -> str:
    if "interac.ca" in sender_low or "e-transfer" in subject_low or "etransfer" in subject_low:
        return "interac"
    if "paypal" in sender_low or "paypal" in subject_low:
        return "paypal"
    if "intuit.com" in sender_low or "quickbooks" in sender_low or "quickbooks" in subject_low:
        return "quickbooks"
    if "wise.com" in sender_low:
        return "wise"
    if "zelle" in sender_low or "zelle" in subject_low:
        return "zelle"
    if "venmo" in sender_low or "venmo" in subject_low:
        return "venmo"
    if "squareup" in sender_low or "square" in subject_low:
        return "square"
    if "stripe.com" in sender_low:
        return "stripe"
    return "bank"


def parse_payment_confirmation(
    *,
    account: str,
    sender: str,
    subject: str,
    date_iso: str,
    thread_id_hex: str = "",
    gmail_url: str = "",
    own_names: set[str] | None = None,
    body_snippet: str = "",
) -> PaymentRecord | None:
    """Parse an outgoing money-transfer or vendor payment receipt email into a PaymentRecord."""
    subj = " ".join((subject or "").split()).strip()
    if not subj:
        return None
    if NON_OUTGOING_PAYMENT_RE.search(subj):
        return None

    sender_low = (sender or "").lower()
    subj_low = subj.lower()
    rail = _detect_rail(sender_low, subj_low)

    amount: float | None = None
    amount_str = ""
    payee = ""
    evidence_kind = "transfer"
    invoice_ref = ""

    m1 = _INTERAC_YOUR_TO_RE.search(subj)
    if m1:
        amount, amount_str = _parse_amount(m1.group(1))
        payee = m1.group(2).strip(" .,-:")
    else:
        m2 = _INTERAC_ACCEPTED_RE.search(subj)
        if m2:
            payee = m2.group(1).strip(" .,-:")
            amount, amount_str = _parse_amount(m2.group(2))
        else:
            m3 = _GENERIC_SENT_TO_RE.search(subj)
            if m3:
                amount, amount_str = _parse_amount(m3.group(1))
                payee = m3.group(2).strip(" .,-:")
            else:
                m4 = _RECEIPT_PAYMENT_TO_RE.search(subj)
                if m4:
                    payee = m4.group(1).strip(" .,-:")
                    amts = extract_dollar_amounts(f"{subj}\n{body_snippet[:1200]}")
                    if amts:
                        amount = amts[0]
                        amount_str = f"${amount:,.2f}"
                else:
                    # Rail 2: Vendor payment receipts (QuickBooks, Square, Stripe, Wave, vendor "Paid Invoice")
                    m_qb = _QB_CONFIRM_RE.search(subj)
                    if m_qb:
                        invoice_ref = (m_qb.group(1) or "").strip(" .,-:#")
                        payee = m_qb.group(2).strip(" .,-:")
                        evidence_kind = "vendor_receipt"
                    else:
                        m_vr = _VENDOR_RECEIPT_FROM_RE.search(subj)
                        if m_vr:
                            payee = m_vr.group(1).strip(" .,-:")
                            evidence_kind = "vendor_receipt"
                            if rail == "bank":
                                rail = "vendor_receipt"
                        elif _THANK_YOU_PAYMENT_RE.search(subj):
                            disp, addr = parseaddr(sender or "")
                            dom_stem = addr.split("@")[-1].split(".")[0] if "@" in addr else ""
                            payee = (disp or dom_stem).strip(" .,-:\"'")
                            evidence_kind = "vendor_receipt"
                            if rail == "bank":
                                rail = "vendor_receipt"
                    if evidence_kind == "vendor_receipt" and payee:
                        combined = f"{subj}\n{body_snippet[:1600]}"
                        if not invoice_ref:
                            invoice_ref = extract_invoice_ref(combined)
                        amts = extract_dollar_amounts(combined)
                        if amts:
                            amount = amts[0]
                            amount_str = f"${amount:,.2f}"

    if not payee:
        return None
    if not invoice_ref:
        invoice_ref = extract_invoice_ref(subj)

    # Skip self-transfers (e.g. moving money to your own name between accounts, including middle initials)
    if own_names:
        payee_collapsed = _collapse_alnum(payee)
        payee_no_mi = _collapse_no_middle_initial(payee)
        for own in own_names:
            own_c = _collapse_alnum(own)
            own_no_mi = _collapse_no_middle_initial(own)
            if own_c and len(own_c) >= 6 and (payee_collapsed == own_c or own_c in payee_collapsed):
                return None
            if own_no_mi and len(own_no_mi) >= 6 and payee_no_mi == own_no_mi:
                return None

    return PaymentRecord(
        account=account,
        thread_id_hex=thread_id_hex,
        gmail_url=gmail_url,
        date_iso=date_iso,
        amount=amount,
        amount_str=amount_str,
        payee=payee,
        rail=rail,
        evidence_kind=evidence_kind,
        invoice_ref=invoice_ref,
        subject=subj[:180],
    )


def parse_sent_payment_proof(
    *,
    account: str,
    to_header: str,
    cc_header: str,
    subject: str,
    body_snippet: str,
    date_iso: str,
    own_emails: set[str],
    thread_id_hex: str = "",
    gmail_url: str = "",
) -> PaymentRecord | None:
    """Parse a user's own Sent email confirming completed payment or remittance on a thread."""
    subj = " ".join((subject or "").split()).strip()
    # Only inspect the user's top reply text (above quoted "> " or "On ... wrote:")
    fresh_lines: list[str] = []
    for line in (body_snippet or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(">") or re.match(r"^On .+ wrote:$", stripped) or stripped.startswith("-----Original Message"):
            break
        fresh_lines.append(stripped)
    fresh_text = "\n".join(fresh_lines).strip()
    combined = f"{subj}\n{fresh_text}"
    if not _SENT_PROOF_POS_RE.search(combined):
        return None
    if _SENT_PROOF_NEG_RE.search(fresh_text or subj):
        return None

    # Find primary external recipient as payee
    recipients = getaddresses([to_header or "", cc_header or ""])
    ext = [
        (name.strip(), addr.strip().lower())
        for name, addr in recipients
        if addr and addr.strip().lower() not in own_emails
    ]
    if not ext:
        return None
    rec_name, rec_addr = ext[0]
    dom_stem = rec_addr.split("@")[-1].split(".")[0] if "@" in rec_addr else ""
    payee = rec_name or dom_stem or rec_addr
    if dom_stem and dom_stem not in _PAYEE_STOPWORDS and dom_stem.lower() not in payee.lower():
        payee = f"{payee} ({dom_stem})"

    invoice_ref = extract_invoice_ref(combined)
    amts = extract_dollar_amounts(fresh_text or subj)
    amount = amts[0] if amts else None
    amount_str = f"${amount:,.2f}" if amount is not None else ""

    return PaymentRecord(
        account=account,
        thread_id_hex=thread_id_hex,
        gmail_url=gmail_url,
        date_iso=date_iso,
        amount=amount,
        amount_str=amount_str,
        payee=payee[:80],
        rail="sent_proof",
        evidence_kind="sent_proof",
        invoice_ref=invoice_ref,
        subject=subj[:180],
    )


def _collapse_alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _collapse_no_middle_initial(text: str) -> str:
    parts = [p for p in re.findall(r"[a-z]+", (text or "").lower()) if len(p) > 1]
    return "".join(parts)


def _tokenize_name(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {w for w in words if w not in _PAYEE_STOPWORDS and not w.isdigit()}


def _is_platform_or_forwarded(counterparty: str, subject: str) -> bool:
    subj_low = (subject or "").strip().lower()
    if subj_low.startswith(("fwd:", "fw:")):
        return True
    cp_low = (counterparty or "").lower()
    if not cp_low.strip():
        return True
    return any(dom in cp_low for dom in _BILLING_PLATFORM_DOMAINS)


def _build_invoice_payee_hints(counterparty: str, subject: str) -> tuple[set[str], set[str]]:
    """Return `(meaningful_tokens, collapsed_stems)` representing who is billing the user."""
    tokens: set[str] = set()
    collapsed_stems: set[str] = set()

    cp = counterparty or ""
    # Extract display name portion before `<email>`
    display_part = re.sub(r"<[^>]+>", "", cp).strip(' "\'')
    if display_part:
        tokens.update(_tokenize_name(display_part))
        disp_c = _collapse_alnum(display_part)
        if len(disp_c) >= 8:
            collapsed_stems.add(disp_c)

    for email_match in re.findall(r"[\w.+-]+@([\w.-]+)", cp.lower()):
        dom_parts = email_match.split(".")
        stem = dom_parts[0]
        # Skip consumer webmail and billing relay domains as payee identifiers
        is_platform = any(email_match.endswith(d) for d in _BILLING_PLATFORM_DOMAINS)
        if not is_platform and stem not in _PAYEE_STOPWORDS and len(stem) >= 4:
            tokens.add(stem)
            collapsed_stems.add(_collapse_alnum(stem))

    for local_match in re.findall(r"([\w.+-]+)@[\w.-]+", cp.lower()):
        local_c = _collapse_alnum(local_match)
        if len(local_c) >= 8 and local_c not in _PAYEE_STOPWORDS:
            collapsed_stems.add(local_c)
        for part in re.findall(r"[a-z]{4,}", local_match):
            if part not in _PAYEE_STOPWORDS:
                tokens.add(part)

    # Only pull vendor tokens from the subject for forwarded emails or generic billing platforms
    # (prevents street addresses or topic nouns in regular subjects from matching unrelated payees).
    if _is_platform_or_forwarded(cp, subject):
        tokens.update(_tokenize_name(subject))
    return tokens, collapsed_stems


def _payee_matches(
    payment_payee: str,
    invoice_tokens: set[str],
    invoice_stems: set[str],
) -> bool:
    payee_tokens = _tokenize_name(payment_payee)
    payee_collapsed = _collapse_alnum(payment_payee)
    if not payee_tokens and not payee_collapsed:
        return False

    # 1. Collapsed domain/display stem match (e.g. "quickmove" in "quickmoveinc",
    #    "acmearchitect" in "acmearchitects", "maplelakeassociation")
    for stem in invoice_stems:
        if len(stem) >= 5 and (stem in payee_collapsed or (len(payee_collapsed) >= 5 and payee_collapsed in stem)):
            return True

    # 2. Direct token overlap (require >=1 strong surname/brand token of len >= 5, OR >=2 overlapping tokens)
    overlap = payee_tokens & invoice_tokens
    if len(overlap) >= 2:
        return True
    if any(len(tok) >= 5 for tok in overlap):
        return True

    # 3. Compound substring match on distinctive tokens (len >= 6, e.g. "westwood" in "westwoodaccounts")
    for p_tok in payee_tokens:
        if len(p_tok) < 6:
            continue
        for i_tok in invoice_tokens:
            if len(i_tok) < 6:
                continue
            if p_tok in i_tok or i_tok in p_tok:
                return True
    return False


def _parse_iso_dt(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def match_payments_for_invoice(
    *,
    invoice_date_iso: str,
    counterparty: str,
    subject: str,
    body_text: str = "",
    payments: list[PaymentRecord],
    max_days_after: int = 120,
    allow_days_before: int = 2,
) -> PaymentMatch | None:
    """Check whether any completed outgoing money transfers match an invoice by payee, date, and amount."""
    if not payments:
        return None
    inv_dt = _parse_iso_dt(invoice_date_iso)
    inv_tokens, inv_stems = _build_invoice_payee_hints(counterparty, subject)
    if not inv_tokens and not inv_stems:
        return None

    inv_amounts = extract_dollar_amounts(f"{subject}\n{body_text[:4000]}")

    window_matches: list[tuple[datetime | None, PaymentRecord]] = []
    for p in payments:
        if not _payee_matches(p.payee, inv_tokens, inv_stems):
            continue
        p_dt = _parse_iso_dt(p.date_iso)
        if inv_dt is not None and p_dt is not None:
            if p_dt < inv_dt - timedelta(days=allow_days_before):
                continue
            if p_dt > inv_dt + timedelta(days=max_days_after):
                continue
        window_matches.append((p_dt, p))

    if not window_matches:
        return None

    # Sort closest after invoice date first
    window_matches.sort(key=lambda tup: tup[0] or datetime.min.replace(tzinfo=UTC))

    # 0. Exact invoice number match (e.g. QuickBooks "Payment confirmation: Invoice #3610" or Sent proof)
    inv_ref_norm = normalize_invoice_ref(extract_invoice_ref(f"{subject}\n{body_text[:1500]}"))
    if inv_ref_norm:
        for _, p in window_matches:
            if p.invoice_ref and normalize_invoice_ref(p.invoice_ref) == inv_ref_norm:
                amt_desc = f" ({p.amount_str})" if p.amount_str else ""
                return PaymentMatch(
                    confidence="high",
                    reason=(
                        f"Matched {p.rail} confirmation for Invoice #{p.invoice_ref}{amt_desc} "
                        f"to {p.payee} on {p.date_iso[:10]}"
                    ),
                    total_paid=p.amount,
                    payments=[p],
                )

    # 1. Exact single-transfer amount + payee match
    if inv_amounts:
        for _, p in window_matches:
            if p.amount is None:
                continue
            for amt in inv_amounts:
                if abs(p.amount - amt) <= 0.05:
                    return PaymentMatch(
                        confidence="high",
                        reason=(
                            f"Matched {p.rail} transfer of {p.amount_str} to {p.payee} "
                            f"on {p.date_iso[:10]} (exact amount match)"
                        ),
                        total_paid=p.amount,
                        payments=[p],
                    )

        # 2. Split-day transfer pair summing to invoice amount (e.g. daily Interac $3,000 limit)
        priced = [(dt, p) for dt, p in window_matches if p.amount is not None]
        for i in range(len(priced)):
            dt1, p1 = priced[i]
            for j in range(i + 1, len(priced)):
                dt2, p2 = priced[j]
                if dt1 and dt2 and abs((dt2 - dt1).days) > 4:
                    continue
                pair_sum = round((p1.amount or 0.0) + (p2.amount or 0.0), 2)
                for amt in inv_amounts:
                    if abs(pair_sum - amt) <= 0.05:
                        return PaymentMatch(
                            confidence="high",
                            reason=(
                                f"Matched split {p1.rail} transfers ({p1.amount_str} + {p2.amount_str} = "
                                f"${pair_sum:,.2f}) to {p1.payee} around {p1.date_iso[:10]}"
                            ),
                            total_paid=pair_sum,
                            payments=[p1, p2],
                        )

    # 3. Medium confidence: same payee received a completed transfer on/after the invoice date
    matched_list = [p for _, p in window_matches[:3]]
    total_paid = round(sum(p.amount for p in matched_list if p.amount is not None), 2) or None
    first = matched_list[0]
    amt_desc = f" of {first.amount_str}" if first.amount_str else ""
    extra = f" (+{len(matched_list) - 1} more)" if len(matched_list) > 1 else ""
    return PaymentMatch(
        confidence="medium",
        reason=(
            f"Completed {first.rail} transfer{amt_desc} to {first.payee} "
            f"on {first.date_iso[:10]}{extra} (after invoice date)"
        ),
        total_paid=total_paid,
        payments=matched_list,
    )


def scan_account_payment_confirmations(
    account: EmailAccountConfig,
    cfg: AppConfig,
    *,
    lookback: str = "60d",
    max_messages: int = 250,
    include_sent_proofs: bool = True,
) -> list[PaymentRecord]:
    """Read-only IMAP scan of outgoing transfers, vendor payment receipts, and Sent payment proofs."""
    own_names: set[str] = set()
    if cfg.user_identity.name:
        own_names.add(cfg.user_identity.name)
    for alias in cfg.user_identity.mention_aliases:
        if "@" not in alias and len(alias.strip()) >= 6:
            own_names.add(alias.strip())
    own_emails = cfg.user_identity.own_emails_lower()
    own_emails.add(account.email.strip().lower())

    conn = _open_imap(account, cfg, timeout=30)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            return []

        records: list[PaymentRecord] = []

        # Rail 1 & Rail 2: Run authoritative transfer rails separately from high-volume retail receipts
        # so multi-year Interac / QuickBooks / Wise / Zelle transfers are NEVER truncated by retail receipts.
        primary_uids = _imap_search_uids(conn, f"newer_than:{lookback} {PRIMARY_TRANSFER_QUERY_BASE}")
        secondary_uids = _imap_search_uids(conn, f"newer_than:{lookback} {SECONDARY_RECEIPT_QUERY_BASE}")
        target_uids = sorted(
            set(primary_uids[-1500:]) | set(secondary_uids[-max_messages:]),
            key=int,
        )
        if target_uids:
            uid_to_thr: dict[str, str] = {}
            for chunk in _chunked(target_uids, 400):
                typ_m, rows_m = conn.uid("FETCH", ",".join(chunk), "(UID X-GM-THRID)")
                if typ_m != "OK" or not rows_m:
                    continue
                for row in rows_m:
                    line = row[0] if isinstance(row, tuple) else row
                    if not isinstance(line, bytes):
                        continue
                    mu = UID_RE.search(line)
                    mt = THRID_RE.search(line)
                    if mu and mt:
                        uid_to_thr[mu.group(1).decode("ascii")] = mt.group(1).decode("ascii")
            hdrs = _fetch_headers_batch(conn, target_uids, "FROM SUBJECT DATE", chunk_size=250)

            # First pass: parse from headers, and identify vendor receipts needing lightweight body snippets for dollar amount
            receipt_uids_needing_body: list[str] = []
            prelim: list[tuple[str, PaymentRecord]] = []
            for uid in target_uids:
                hdr = hdrs.get(uid)
                if hdr is None:
                    continue
                thr_dec = uid_to_thr.get(uid, "")
                hex_id, url = gmail_thread_url(account.email, thr_dec) if thr_dec else ("", "")
                rec = parse_payment_confirmation(
                    account=account.email,
                    sender=decode_mime_header(hdr.get("From")),
                    subject=decode_mime_header(hdr.get("Subject")),
                    date_iso=_parse_date_iso(hdr.get("Date")),
                    thread_id_hex=hex_id,
                    gmail_url=url,
                    own_names=own_names,
                )
                if rec is not None:
                    prelim.append((uid, rec))
                    if rec.evidence_kind == "vendor_receipt" and rec.amount is None and len(receipt_uids_needing_body) < 60:
                        receipt_uids_needing_body.append(uid)

            if receipt_uids_needing_body:
                bodies = _fetch_body_previews_batch(conn, receipt_uids_needing_body, chunk_size=30)
                for uid, rec in prelim:
                    if uid in bodies and rec.amount is None:
                        btxt = bodies[uid]
                        amts = extract_dollar_amounts(btxt)
                        if amts:
                            rec.amount = amts[0]
                            rec.amount_str = f"${amts[0]:,.2f}"
                        if not rec.invoice_ref:
                            rec.invoice_ref = extract_invoice_ref(btxt)
            records.extend(rec for _, rec in prelim)

        # Rail 3: Cross-thread Sent-mail payment proofs
        if include_sent_proofs:
            sent_q = f"newer_than:{lookback} {SENT_PAYMENT_PROOF_QUERY_BASE}"
            sent_uids = _imap_search_uids(conn, sent_q)
            if sent_uids:
                target_sent = sent_uids[-80:]
                s_thr: dict[str, str] = {}
                for chunk in _chunked(target_sent, 200):
                    typ_s, rows_s = conn.uid("FETCH", ",".join(chunk), "(UID X-GM-THRID)")
                    if typ_s != "OK" or not rows_s:
                        continue
                    for row in rows_s:
                        line = row[0] if isinstance(row, tuple) else row
                        if not isinstance(line, bytes):
                            continue
                        mu = UID_RE.search(line)
                        mt = THRID_RE.search(line)
                        if mu and mt:
                            s_thr[mu.group(1).decode("ascii")] = mt.group(1).decode("ascii")
                s_hdrs = _fetch_headers_batch(conn, target_sent, "TO CC SUBJECT DATE", chunk_size=200)
                s_bodies = _fetch_body_previews_batch(conn, target_sent, chunk_size=30)
                for uid in target_sent:
                    hdr = s_hdrs.get(uid)
                    if hdr is None:
                        continue
                    thr_dec = s_thr.get(uid, "")
                    hex_id, url = gmail_thread_url(account.email, thr_dec) if thr_dec else ("", "")
                    proof = parse_sent_payment_proof(
                        account=account.email,
                        to_header=decode_mime_header(hdr.get("To")),
                        cc_header=decode_mime_header(hdr.get("Cc")),
                        subject=decode_mime_header(hdr.get("Subject")),
                        body_snippet=s_bodies.get(uid, ""),
                        date_iso=_parse_date_iso(hdr.get("Date")),
                        own_emails=own_emails,
                        thread_id_hex=hex_id,
                        gmail_url=url,
                    )
                    if proof is not None:
                        records.append(proof)

        return records
    finally:
        _safe_close(conn)


def collect_all_payment_confirmations(
    cfg: AppConfig,
    *,
    lookback: str = "60d",
    max_messages_per_account: int = 300,
    include_sent_proofs: bool = True,
) -> tuple[list[PaymentRecord], list[str]]:
    """Collect and deduplicate payment confirmations across all enabled accounts and evidence rails."""
    all_records: list[PaymentRecord] = []
    errors: list[str] = []
    for acc in cfg.email.accounts:
        if not acc.enabled:
            continue
        try:
            all_records.extend(
                scan_account_payment_confirmations(
                    acc,
                    cfg,
                    lookback=lookback,
                    max_messages=max_messages_per_account,
                    include_sent_proofs=include_sent_proofs,
                )
            )
        except Exception as exc:
            errors.append(f"payments[{acc.email}]: {type(exc).__name__}: {exc}")

    # Deduplicate forwarded copies across accounts by (date_day, amount, evidence_kind, collapsed_payee, invoice_ref)
    preferred = (
        getattr(cfg, "default_draft_account", lambda: cfg.email.draft_account)()
        if callable(getattr(cfg, "default_draft_account", None))
        else cfg.email.draft_account
    ).lower()
    all_records.sort(key=lambda r: (0 if r.account.lower() == preferred else 1, r.date_iso))

    deduped: list[PaymentRecord] = []
    seen: set[tuple[str, float | None, str, str, str]] = set()
    for rec in all_records:
        key = (
            rec.date_iso[:10],
            rec.amount,
            rec.evidence_kind,
            _collapse_alnum(rec.payee)[:24],
            normalize_invoice_ref(rec.invoice_ref),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(rec)

    deduped.sort(key=lambda r: r.date_iso, reverse=True)
    return deduped, errors


def payment_match_summary_dict(match: PaymentMatch) -> dict[str, Any]:
    """Serialise a PaymentMatch compactly for ActionItem context or Gemini prompts."""
    return {
        "confidence": match.confidence,
        "reason": match.reason,
        "total_paid": match.total_paid,
        "transfers": [
            {
                "date": p.date_iso[:10],
                "amount": p.amount_str,
                "payee": p.payee,
                "rail": p.rail,
                "evidence_kind": p.evidence_kind,
                "invoice_ref": p.invoice_ref,
                "gmail_url": p.gmail_url,
            }
            for p in match.payments
        ],
    }
