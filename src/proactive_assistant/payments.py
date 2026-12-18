"""Multi-rail payment & money-transfer confirmation indexer and invoice reconciliation.

Supports Interac e-Transfer, PayPal, Wise, Zelle, Venmo, Square/Stripe receipts, and
bank bill-payment confirmations across read-only Gmail IMAP (BODY.PEEK only).
Detects both single transfers and split-day transfers (e.g. daily Interac e-Transfer caps).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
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
    _fetch_headers_batch,
    _imap_search_uids,
)

log = logging.getLogger("proactive_assistant.payments")

PAYMENT_CONFIRMATION_QUERY_BASE = (
    "(from:payments.interac.ca OR from:paypal.com OR from:intl.paypal.com "
    "OR from:wise.com OR from:zellepay.com OR from:venmo.com "
    "OR from:messaging.squareup.com OR from:stripe.com "
    "OR subject:e-Transfer OR subject:(Receipt Payment) "
    "OR subject:(Payment confirmation) OR subject:(Bill payment) "
    "OR subject:(wire transfer) OR subject:(You sent payment))"
)

INVOICE_SIGNAL_RE = re.compile(
    r"\b(invoice|inv\s*#|balance\s+due|amount\s+due|total\s+due|payment\s+due|"
    r"past\s+due|overdue|deductible|remit\s+payment|missed\s+payment|"
    r"statement\s+of\s+account|outstanding\s+balance|final\s+balance|"
    r"due\s+upon\s+receipt|e-?transfer|direct\s+deposit)\b",
    re.IGNORECASE,
)

NON_OUTGOING_PAYMENT_RE = re.compile(
    r"\b(expired|declined|cancell?ed|failed|returned|rejected|"
    r"request\s+for\s+money|sent\s+you\s+\$|you['’]ve\s+received|"
    r"you\s+received|has\s+sent\s+you|payment\s+requested|"
    r"overdue|past\s+due|your\s+payment\s+is\s+due|follow\s*up)\b",
    re.IGNORECASE,
)

DOLLAR_AMOUNT_RE = re.compile(
    r"(?:CA\$|US\$|CAD\s*|USD\s*|\$)\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)",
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
    subject: str = ""


class PaymentMatch(BaseModel):
    confidence: str  # "high" (exact_amount_and_payee / split_amount_and_payee) | "medium" (payee_after_invoice)
    reason: str
    total_paid: float | None = None
    payments: list[PaymentRecord] = Field(default_factory=list)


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
) -> PaymentRecord | None:
    """Parse an outgoing settled money-transfer confirmation email into a PaymentRecord."""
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
                    amts = extract_dollar_amounts(subj)
                    if amts:
                        amount = amts[0]
                        amount_str = f"${amount:,.2f}"

    if not payee:
        return None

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
) -> list[PaymentRecord]:
    """Read-only IMAP scan of outgoing money-transfer & payment confirmations for one account."""
    own_names: set[str] = set()
    if cfg.user_identity.name:
        own_names.add(cfg.user_identity.name)
    for alias in cfg.user_identity.mention_aliases:
        if "@" not in alias and len(alias.strip()) >= 6:
            own_names.add(alias.strip())

    conn = _open_imap(account, cfg, timeout=30)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            return []

        query = f"newer_than:{lookback} {PAYMENT_CONFIRMATION_QUERY_BASE}"
        uids = _imap_search_uids(conn, query)
        if not uids:
            return []

        target_uids = uids[-max_messages:]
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

        records: list[PaymentRecord] = []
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
                records.append(rec)
        return records
    finally:
        _safe_close(conn)


def collect_all_payment_confirmations(
    cfg: AppConfig,
    *,
    lookback: str = "60d",
    max_messages_per_account: int = 300,
) -> tuple[list[PaymentRecord], list[str]]:
    """Collect and deduplicate outgoing payment confirmations across all enabled accounts."""
    all_records: list[PaymentRecord] = []
    errors: list[str] = []
    for acc in cfg.email.accounts:
        if not acc.enabled:
            continue
        try:
            all_records.extend(
                scan_account_payment_confirmations(
                    acc, cfg, lookback=lookback, max_messages=max_messages_per_account
                )
            )
        except Exception as exc:
            errors.append(f"payments[{acc.email}]: {type(exc).__name__}: {exc}")

    # Deduplicate forwarded copies across accounts by (date_day, amount, collapsed_payee)
    preferred = (
        getattr(cfg, "default_draft_account", lambda: cfg.email.draft_account)()
        if callable(getattr(cfg, "default_draft_account", None))
        else cfg.email.draft_account
    ).lower()
    all_records.sort(key=lambda r: (0 if r.account.lower() == preferred else 1, r.date_iso))

    deduped: list[PaymentRecord] = []
    seen: set[tuple[str, float | None, str]] = set()
    for rec in all_records:
        key = (rec.date_iso[:10], rec.amount, _collapse_alnum(rec.payee)[:24])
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
                "gmail_url": p.gmail_url,
            }
            for p in match.payments
        ],
    }
