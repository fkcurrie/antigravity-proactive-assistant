"""Standalone IPv4-enforced Gmail IMAP connector (strictly read + draft-only, zero SMTP send)."""

from __future__ import annotations

import contextlib
import email
import imaplib
import re
import socket
from collections.abc import Iterator
from datetime import datetime
from email.header import decode_header
from email.message import EmailMessage, Message
from email.utils import format_datetime, make_msgid, parseaddr, parsedate_to_datetime
from typing import Any

from proactive_assistant.config import AppConfig, EmailAccountConfig, resolve_secret_env
from proactive_assistant.models import EmailMessageSummary, EmailThreadSnapshot
from proactive_assistant.pdf_extract import extract_pdf_text_from_bytes

MAX_FULL_FETCH_BYTES = 1_500_000  # Size-gate multi-MB attachments during scans

THRID_RE = re.compile(rb"X-GM-THRID\s+(\d+)")
UID_RE = re.compile(rb"UID\s+(\d+)")
SIZE_RE = re.compile(rb"RFC822\.SIZE\s+(\d+)")
LABELS_RE = re.compile(rb"X-GM-LABELS\s+\(([^)]*)\)")


class GmailConfigError(RuntimeError):
    """Raised when an IMAP account lacks credentials or cannot connect."""


@contextlib.contextmanager
def force_ipv4() -> Iterator[None]:
    """Force IPv4 resolution to avoid transient IPv6 blackholes on imap.gmail.com."""
    orig = socket.getaddrinfo

    def _ipv4_only(
        host: Any,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        return orig(host, port, socket.AF_INET, type, proto, flags)

    socket.getaddrinfo = _ipv4_only  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.getaddrinfo = orig


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return " ".join("".join(parts).split())


def collapse_header(value: str) -> str:
    """Collapse folded RFC 5322 header newlines so Python 3.13 EmailMessage accepts them."""
    return " ".join(value.split())


def extract_body_and_attachments(msg: Message) -> tuple[str, list[str]]:
    """Extract clean plain-text body and attachment filenames from an email.message.Message."""
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    attachments: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = str(part.get("Content-Disposition") or "").lower()
            filename = part.get_filename()
            if filename:
                attachments.append(decode_mime_header(filename))
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_chunks.append(text)
            elif ctype == "text/html":
                html_chunks.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_chunks.append(text)
            else:
                plain_chunks.append(text)

    if plain_chunks:
        body = "\n".join(plain_chunks).strip()
    elif html_chunks:
        raw_html = "\n".join(html_chunks)
        body = re.sub(r"<style[^>]*>.*?</style>", " ", raw_html, flags=re.I | re.S)
        body = re.sub(r"<script[^>]*>.*?</script>", " ", body, flags=re.I | re.S)
        body = re.sub(r"<[^>]+>", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
    else:
        body = ""
    return body, attachments


def extract_pdf_attachments_from_message(
    msg: Message,
    *,
    max_pdfs: int = 2,
    max_pdf_bytes: int = 10_000_000,
    max_chars: int = 5000,
) -> tuple[str, bool]:
    """Extract text (with scanned OCR fallback) from PDF attachments on a MIME message."""
    if not msg.is_multipart() and msg.get_content_type() != "application/pdf":
        return "", False

    chunks: list[str] = []
    any_ocr = False
    processed = 0

    for part in msg.walk():
        if processed >= max_pdfs:
            break
        ctype = (part.get_content_type() or "").lower()
        raw_name = part.get_filename()
        filename = decode_mime_header(raw_name) if raw_name else ""
        is_pdf = ctype == "application/pdf" or filename.lower().endswith(".pdf")
        if not is_pdf:
            continue
        payload = part.get_payload(decode=True)
        if not payload or len(payload) > max_pdf_bytes:
            continue
        processed += 1
        text, used_ocr = extract_pdf_text_from_bytes(
            payload,
            filename=filename or f"attachment_{processed}.pdf",
            max_pages=6,
            max_chars=max_chars,
        )
        if text.strip():
            any_ocr = any_ocr or used_ocr
            label = filename or f"attachment_{processed}.pdf"
            tag = " (OCR)" if used_ocr else ""
            chunks.append(f"[PDF Attachment: {label}{tag}]\n{text.strip()}")

    combined = "\n\n".join(chunks).strip()
    return combined[:max_chars], any_ocr


def build_reply_draft_message(
    *,
    from_email: str,
    to_addrs: str,
    subject: str,
    body_text: str,
    cc_addrs: str = "",
    in_reply_to: str = "",
    references: str = "",
) -> EmailMessage:
    """Build an RFC 5322 reply draft message with safe collapsed headers."""
    draft = EmailMessage()
    draft["From"] = collapse_header(from_email)
    draft["To"] = collapse_header(to_addrs)
    if cc_addrs.strip():
        draft["Cc"] = collapse_header(cc_addrs)
    clean_subj = collapse_header(subject)
    if clean_subj and not clean_subj.lower().startswith("re:"):
        clean_subj = f"Re: {clean_subj}"
    draft["Subject"] = clean_subj or "(No subject)"
    draft["Date"] = format_datetime(datetime.now().astimezone())
    draft["Message-ID"] = make_msgid(domain=from_email.split("@")[-1] if "@" in from_email else "localhost")

    clean_irt = collapse_header(in_reply_to)
    clean_refs = collapse_header(references)
    if clean_irt:
        draft["In-Reply-To"] = clean_irt
        if clean_refs:
            if clean_irt not in clean_refs:
                draft["References"] = f"{clean_refs} {clean_irt}"
            else:
                draft["References"] = clean_refs
        else:
            draft["References"] = clean_irt
    elif clean_refs:
        draft["References"] = clean_refs

    draft.set_content(body_text.rstrip() + "\n", subtype="plain", charset="utf-8")
    return draft


def gmail_thread_url(account_email: str, thread_id_dec: str) -> tuple[str, str]:
    """Convert decimal Gmail X-GM-THRID to lowercase hex and clickable Gmail URL."""
    hex_id = f"{int(thread_id_dec):x}"
    return hex_id, f"https://mail.google.com/mail/u/?authuser={account_email}#all/{hex_id}"


def discover_special_folders(conn: imaplib.IMAP4_SSL) -> dict[str, str]:
    """Dynamically locate Gmail special-use folders (handles British English [Gmail]/Bin, etc.)."""
    special: dict[str, str] = {}
    status, lines = conn.list()
    if status != "OK" or not lines:
        return special
    for raw in lines:
        if not isinstance(raw, bytes):
            continue
        decoded = raw.decode("utf-8", errors="replace")
        m = re.match(r'\((?P<flags>[^)]*)\)\s+"[^"]*"\s+(?P<name>.+)$', decoded)
        if not m:
            continue
        flags = m.group("flags").split()
        name = m.group("name").strip().strip('"')
        for flag in (r"\Drafts", r"\All", r"\Sent", r"\Trash", r"\Junk"):
            if flag in flags:
                special[flag] = name
    return special


def _open_imap(account: EmailAccountConfig, cfg: AppConfig, timeout: int = 15) -> imaplib.IMAP4_SSL:
    secret = resolve_secret_env(account.password_env, cfg)
    if not secret:
        raise GmailConfigError(
            f"Missing password env var '{account.password_env}' for {account.email}. "
            f"Run: proactive-assistant set-imap-password --account {account.email}"
        )
    password = "".join(secret.split())
    with force_ipv4():
        conn = imaplib.IMAP4_SSL(account.imap_host, account.imap_port, timeout=timeout)
        conn.login(account.email, password)
        return conn


def _safe_close(conn: imaplib.IMAP4_SSL) -> None:
    try:
        conn.logout()
    except Exception:
        with contextlib.suppress(Exception):
            conn.shutdown()


def _parse_date_iso(raw_date: str | None) -> str:
    if not raw_date:
        return ""
    try:
        dt = parsedate_to_datetime(raw_date)
        return dt.isoformat()
    except Exception:
        return raw_date.strip()


def _fetch_message_summary(
    conn: imaplib.IMAP4_SSL,
    uid: str,
    size_bytes: int,
    *,
    extract_pdfs: bool = False,
    max_pdf_bytes: int = 10_000_000,
    max_pdfs: int = 2,
) -> EmailMessageSummary | None:
    pdf_text = ""
    pdf_ocr = False
    should_full_fetch = size_bytes <= MAX_FULL_FETCH_BYTES
    if not should_full_fetch and extract_pdfs and size_bytes <= max_pdf_bytes:
        typ_bs, bs_rows = conn.uid("FETCH", uid, "(BODYSTRUCTURE)")
        if typ_bs == "OK" and bs_rows:
            raw_bs = b" ".join(
                (row[0] if isinstance(row, tuple) else row)
                for row in bs_rows
                if isinstance(row, (bytes, tuple))
            ).upper()
            if b"PDF" in raw_bs:
                should_full_fetch = True

    # Size-gate oversized non-PDF messages (e.g., giant media) to headers + part 1
    if not should_full_fetch:
        typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER] BODY.PEEK[1])")
        if typ != "OK" or not data:
            return None
        header_bytes = b""
        part1_bytes = b""
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta, payload = item
            if b"HEADER" in meta:
                header_bytes = payload
            else:
                part1_bytes = payload
        msg = email.message_from_bytes(header_bytes)
        body_text = part1_bytes.decode("utf-8", errors="replace").strip()
        attachments = ["[large attachments omitted during scan]"]
    else:
        typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        if typ != "OK" or not data:
            return None
        raw_bytes = b""
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2:
                raw_bytes = item[1]
                break
        if not raw_bytes:
            return None
        msg = email.message_from_bytes(raw_bytes)
        body_text, attachments = extract_body_and_attachments(msg)
        if extract_pdfs:
            pdf_text, pdf_ocr = extract_pdf_attachments_from_message(
                msg,
                max_pdfs=max_pdfs,
                max_pdf_bytes=max_pdf_bytes,
            )

    sender_full = decode_mime_header(msg.get("From"))
    _, sender_email = parseaddr(sender_full)
    subject = decode_mime_header(msg.get("Subject"))
    snippet = " ".join(body_text.split())[:350]
    return EmailMessageSummary(
        uid=uid,
        message_id=collapse_header(msg.get("Message-ID") or ""),
        sender=sender_full,
        sender_email=sender_email.lower(),
        to=decode_mime_header(msg.get("To")),
        cc=decode_mime_header(msg.get("Cc")),
        subject=subject,
        date_iso=_parse_date_iso(msg.get("Date")),
        snippet=snippet,
        body_text=body_text[:12000],
        has_list_unsubscribe=bool(msg.get("List-Unsubscribe")),
        auto_submitted=(msg.get("Auto-Submitted") or "").strip(),
        precedence=(msg.get("Precedence") or "").strip(),
        attachment_names=attachments,
        pdf_attachments_text=pdf_text,
        pdf_attachments_ocr=pdf_ocr,
        size_bytes=size_bytes,
    )


def scan_account_threads(
    account: EmailAccountConfig,
    cfg: AppConfig,
    *,
    query_override: str | None = None,
    max_threads: int | None = None,
) -> list[EmailThreadSnapshot]:
    """Read-only scan of recent Gmail threads for one account using X-GM-RAW and BODY.PEEK[]."""
    conn = _open_imap(account, cfg)
    try:
        typ, _ = conn.select("INBOX", readonly=True)
        if typ != "OK":
            raise GmailConfigError(f"Unable to select INBOX read-only for {account.email}")

        raw_query = (query_override or account.query).replace('"', "")
        typ, search_data = conn.uid("SEARCH", "X-GM-RAW", f'"{raw_query}"')
        if typ != "OK" or not search_data or not search_data[0]:
            return []

        uids = search_data[0].decode("ascii", errors="ignore").split()
        if not uids:
            return []

        limit = max_threads or cfg.email.max_threads_per_account
        recent_uids = uids[-(limit * 4) :]
        uid_set = ",".join(recent_uids)

        typ, meta_rows = conn.uid(
            "FETCH", uid_set, "(UID X-GM-THRID RFC822.SIZE X-GM-LABELS)"
        )
        if typ != "OK" or not meta_rows:
            return []

        # Group UIDs by X-GM-THRID and pick the latest UID per thread
        threads: dict[str, list[tuple[int, int, list[str]]]] = {}
        for row in meta_rows:
            raw_line = row[0] if isinstance(row, tuple) else row
            if not isinstance(raw_line, bytes):
                continue
            m_uid = UID_RE.search(raw_line)
            m_thr = THRID_RE.search(raw_line)
            if not (m_uid and m_thr):
                continue
            uid_int = int(m_uid.group(1))
            thr_dec = m_thr.group(1).decode("ascii")
            m_size = SIZE_RE.search(raw_line)
            size_b = int(m_size.group(1)) if m_size else 0
            m_lbl = LABELS_RE.search(raw_line)
            labels = (
                m_lbl.group(1).decode("utf-8", errors="replace").split()
                if m_lbl
                else []
            )
            threads.setdefault(thr_dec, []).append((uid_int, size_b, labels))

        # Order threads newest-first by highest UID
        ordered_threads = sorted(
            threads.items(),
            key=lambda kv: max(u for u, _, _ in kv[1]),
            reverse=True,
        )[:limit]

        snapshots: list[EmailThreadSnapshot] = []
        for thr_dec, msg_entries in ordered_threads:
            msg_entries.sort(key=lambda x: x[0])
            latest_uid, latest_size, latest_labels = msg_entries[-1]
            summary = _fetch_message_summary(
                conn,
                str(latest_uid),
                latest_size,
                extract_pdfs=cfg.email.extract_pdf_attachments,
                max_pdf_bytes=cfg.email.max_pdf_attachment_bytes,
                max_pdfs=cfg.email.max_pdfs_per_message,
            )
            if summary is None:
                continue
            hex_id, url = gmail_thread_url(account.email, thr_dec)
            snapshots.append(
                EmailThreadSnapshot(
                    account_name=account.name,
                    account_email=account.email,
                    thread_id_dec=thr_dec,
                    thread_id_hex=hex_id,
                    gmail_url=url,
                    subject=summary.subject,
                    participants=[summary.sender_email],
                    latest_message=summary,
                    message_count=len(msg_entries),
                    labels=latest_labels,
                )
            )
        return snapshots
    finally:
        _safe_close(conn)


def get_thread_messages(
    account: EmailAccountConfig,
    cfg: AppConfig,
    thread_id_hex: str,
    *,
    max_messages: int = 12,
) -> dict[str, Any]:
    """Read-only fetch of messages in a Gmail thread (across All Mail) for deep research."""
    thr_dec = str(int(thread_id_hex, 16)) if not thread_id_hex.isdigit() else thread_id_hex
    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            conn.select("INBOX", readonly=True)

        typ, search_data = conn.uid("SEARCH", "X-GM-THRID", thr_dec)
        if typ != "OK" or not search_data or not search_data[0]:
            return {"account": account.email, "thread_id_hex": f"{int(thr_dec):x}", "messages": []}

        uids = search_data[0].decode("ascii", errors="ignore").split()[-max_messages:]
        uid_set = ",".join(uids)
        typ, sizes = conn.uid("FETCH", uid_set, "(UID RFC822.SIZE)")
        size_map: dict[str, int] = {}
        if typ == "OK" and sizes:
            for row in sizes:
                line = row[0] if isinstance(row, tuple) else row
                if not isinstance(line, bytes):
                    continue
                mu = UID_RE.search(line)
                ms = SIZE_RE.search(line)
                if mu:
                    size_map[mu.group(1).decode("ascii")] = int(ms.group(1)) if ms else 0

        messages: list[dict[str, Any]] = []
        for uid in uids:
            summary = _fetch_message_summary(
                conn,
                uid,
                size_map.get(uid, 0),
                extract_pdfs=cfg.email.extract_pdf_attachments,
                max_pdf_bytes=cfg.email.max_pdf_attachment_bytes,
                max_pdfs=cfg.email.max_pdfs_per_message,
            )
            if summary:
                messages.append(summary.model_dump())

        hex_id, url = gmail_thread_url(account.email, thr_dec)
        return {
            "account": account.email,
            "thread_id_dec": thr_dec,
            "thread_id_hex": hex_id,
            "gmail_url": url,
            "messages": messages,
        }
    finally:
        _safe_close(conn)


def search_account_mail(
    account: EmailAccountConfig,
    cfg: AppConfig,
    raw_query: str,
    *,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Read-only Gmail X-GM-RAW search across All Mail for research & cross-referencing."""
    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            conn.select("INBOX", readonly=True)

        safe_q = raw_query.replace('"', "")
        typ, data = conn.uid("SEARCH", "X-GM-RAW", f'"{safe_q}"')
        if typ != "OK" or not data or not data[0]:
            return []

        uids = data[0].decode("ascii", errors="ignore").split()[-limit:]
        uids.reverse()
        if not uids:
            return []

        uid_set = ",".join(uids)
        typ, meta_rows = conn.uid("FETCH", uid_set, "(UID X-GM-THRID RFC822.SIZE)")
        meta_map: dict[str, tuple[str, int]] = {}
        if typ == "OK" and meta_rows:
            for row in meta_rows:
                line = row[0] if isinstance(row, tuple) else row
                if not isinstance(line, bytes):
                    continue
                mu = UID_RE.search(line)
                mt = THRID_RE.search(line)
                ms = SIZE_RE.search(line)
                if mu and mt:
                    meta_map[mu.group(1).decode("ascii")] = (
                        mt.group(1).decode("ascii"),
                        int(ms.group(1)) if ms else 0,
                    )

        results: list[dict[str, Any]] = []
        for uid in uids:
            thr_dec, size_b = meta_map.get(uid, ("0", 0))
            summary = _fetch_message_summary(conn, uid, size_b)
            if not summary:
                continue
            hex_id, url = gmail_thread_url(account.email, thr_dec) if thr_dec != "0" else ("", "")
            results.append(
                {
                    "account": account.email,
                    "thread_id_hex": hex_id,
                    "gmail_url": url,
                    "uid": summary.uid,
                    "message_id": summary.message_id,
                    "sender": summary.sender,
                    "subject": summary.subject,
                    "date_iso": summary.date_iso,
                    "snippet": summary.snippet,
                    "attachments": summary.attachment_names,
                }
            )
        return results
    finally:
        _safe_close(conn)


def stage_reply_draft(
    account: EmailAccountConfig,
    cfg: AppConfig,
    *,
    to_addrs: str,
    subject: str,
    body_text: str,
    cc_addrs: str = "",
    in_reply_to: str = "",
    references: str = "",
    thread_id_hex: str = "",
) -> dict[str, Any]:
    """Append a threaded draft into [Gmail]/Drafts. Never sends email."""
    draft_msg = build_reply_draft_message(
        from_email=account.email,
        to_addrs=to_addrs,
        cc_addrs=cc_addrs,
        subject=subject,
        body_text=body_text,
        in_reply_to=in_reply_to,
        references=references,
    )
    raw_bytes = draft_msg.as_bytes()

    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        drafts_folder = special.get(r"\Drafts", "[Gmail]/Drafts")
        typ, resp = conn.append(f'"{drafts_folder}"', r"(\Draft)", None, raw_bytes)
        if typ != "OK":
            raise GmailConfigError(f"Failed to append draft to {drafts_folder}: {resp}")
        gmail_url = (
            f"https://mail.google.com/mail/u/?authuser={account.email}#all/{thread_id_hex}"
            if thread_id_hex
            else f"https://mail.google.com/mail/u/?authuser={account.email}#drafts"
        )
        return {
            "status": "staged_draft_only",
            "account": account.email,
            "folder": drafts_folder,
            "to": draft_msg["To"],
            "cc": draft_msg.get("Cc", ""),
            "subject": draft_msg["Subject"],
            "message_id": draft_msg["Message-ID"],
            "in_reply_to": draft_msg.get("In-Reply-To", ""),
            "gmail_url": gmail_url,
        }
    finally:
        _safe_close(conn)


def scan_waiting_sent_threads(
    account: EmailAccountConfig,
    cfg: AppConfig,
    *,
    max_threads: int | None = None,
) -> list[EmailThreadSnapshot]:
    """Read-only scan of sent threads awaiting a counterparty reply (latest message in All Mail is still self)."""
    if not cfg.email.scan_waiting_sent:
        return []
    own_emails = cfg.user_identity.own_emails_lower()
    own_emails.add(account.email.strip().lower())

    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            return []

        raw_q = (
            f"in:sent older_than:{cfg.email.waiting_min_days}d "
            f"newer_than:{cfg.email.waiting_max_days}d -in:drafts -in:chats"
        )
        typ, search_data = conn.uid("SEARCH", "X-GM-RAW", f'"{raw_q}"')
        if typ != "OK" or not search_data or not search_data[0]:
            return []

        limit = max_threads or cfg.email.max_waiting_threads_per_account
        sent_uids = search_data[0].decode("ascii", errors="ignore").split()[-(limit * 3) :]
        if not sent_uids:
            return []

        typ, meta_rows = conn.uid("FETCH", ",".join(sent_uids), "(UID X-GM-THRID)")
        if typ != "OK" or not meta_rows:
            return []

        # Collect distinct thread IDs ordered newest-first
        thr_latest_sent: dict[str, int] = {}
        for row in meta_rows:
            line = row[0] if isinstance(row, tuple) else row
            if not isinstance(line, bytes):
                continue
            mu = UID_RE.search(line)
            mt = THRID_RE.search(line)
            if mu and mt:
                thr_dec = mt.group(1).decode("ascii")
                uid_int = int(mu.group(1))
                if uid_int > thr_latest_sent.get(thr_dec, 0):
                    thr_latest_sent[thr_dec] = uid_int

        ordered_thrs = sorted(thr_latest_sent.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        snapshots: list[EmailThreadSnapshot] = []

        for thr_dec, _ in ordered_thrs:
            # Fetch ALL UIDs in this thread across All Mail to verify nobody replied after us
            typ, thr_data = conn.uid("SEARCH", "X-GM-THRID", thr_dec)
            if typ != "OK" or not thr_data or not thr_data[0]:
                continue
            all_uids = [int(u) for u in thr_data[0].decode("ascii", errors="ignore").split() if u.isdigit()]
            if not all_uids:
                continue
            all_uids.sort()
            latest_uid = str(all_uids[-1])

            typ, sz_rows = conn.uid("FETCH", latest_uid, "(RFC822.SIZE)")
            size_b = 0
            if typ == "OK" and sz_rows:
                first_line = sz_rows[0][0] if isinstance(sz_rows[0], tuple) else sz_rows[0]
                if isinstance(first_line, bytes):
                    ms = SIZE_RE.search(first_line)
                    size_b = int(ms.group(1)) if ms else 0

            summary = _fetch_message_summary(conn, latest_uid, size_b)
            if summary is None:
                continue
            # Only a waiting thread if the absolute latest message in the thread is STILL from us
            if summary.sender_email.strip().lower() not in own_emails:
                continue

            hex_id, url = gmail_thread_url(account.email, thr_dec)
            snapshots.append(
                EmailThreadSnapshot(
                    account_name=account.name,
                    account_email=account.email,
                    thread_id_dec=thr_dec,
                    thread_id_hex=hex_id,
                    gmail_url=url,
                    subject=summary.subject,
                    participants=[summary.sender_email],
                    latest_message=summary,
                    message_count=len(all_uids),
                    labels=[],
                )
            )
        return snapshots
    finally:
        _safe_close(conn)


def list_draft_thread_ids(
    account: EmailAccountConfig,
    cfg: AppConfig,
    *,
    max_drafts: int = 150,
) -> set[str]:
    """Read-only lookup of hex X-GM-THRID values that already have an open draft."""
    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        drafts_folder = special.get(r"\Drafts", "[Gmail]/Drafts")
        typ, _ = conn.select(f'"{drafts_folder}"', readonly=True)
        if typ != "OK":
            return set()
        typ, data = conn.uid("SEARCH", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return set()
        uids = data[0].decode("ascii", errors="ignore").split()[-max_drafts:]
        if not uids:
            return set()
        typ, rows = conn.uid("FETCH", ",".join(uids), "(X-GM-THRID)")
        if typ != "OK" or not rows:
            return set()
        found: set[str] = set()
        for row in rows:
            line = row[0] if isinstance(row, tuple) else row
            if not isinstance(line, bytes):
                continue
            m = THRID_RE.search(line)
            if m:
                found.add(f"{int(m.group(1)):x}".lower())
        return found
    finally:
        _safe_close(conn)


def check_thread_resolutions(
    account: EmailAccountConfig,
    cfg: AppConfig,
    tracked_threads: list[tuple[str, str, bool]],
) -> dict[str, dict[str, Any]]:
    """Read-only check whether tracked threads were resolved externally (user or counterparty replied).

    Args:
        tracked_threads: list of `(thread_id_hex, tracked_latest_uid, is_followup_mode)`.
    Returns:
        Mapping of `thread_id_hex.lower()` -> `{"resolved": True, "reason": ..., "latest_sender": ...}`
        for threads where a newer reply resolved the pending action.
    """
    if not tracked_threads:
        return {}
    own_emails = cfg.user_identity.own_emails_lower()
    own_emails.add(account.email.strip().lower())

    resolved: dict[str, dict[str, Any]] = {}
    conn = _open_imap(account, cfg)
    try:
        special = discover_special_folders(conn)
        folder = special.get(r"\All", "[Gmail]/All Mail")
        typ, _ = conn.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            return {}

        for thr_hex, tracked_uid_str, is_followup in tracked_threads:
            try:
                thr_dec = str(int(thr_hex, 16)) if not thr_hex.isdigit() else thr_hex
            except ValueError:
                continue
            typ, sdata = conn.uid("SEARCH", "X-GM-THRID", thr_dec)
            if typ != "OK" or not sdata or not sdata[0]:
                continue
            uids = [int(u) for u in sdata[0].decode("ascii", errors="ignore").split() if u.isdigit()]
            if not uids:
                continue
            uids.sort()
            latest_uid = uids[-1]
            tracked_uid = int(tracked_uid_str) if tracked_uid_str.isdigit() else 0
            if tracked_uid and latest_uid <= tracked_uid:
                continue

            typ, hdata = conn.uid("FETCH", str(latest_uid), "(BODY.PEEK[HEADER.FIELDS (FROM DATE)])")
            if typ != "OK" or not hdata:
                continue
            header_bytes = b""
            for item in hdata:
                if isinstance(item, tuple) and len(item) >= 2:
                    header_bytes = item[1]
                    break
            if not header_bytes:
                continue
            hdr = email.message_from_bytes(header_bytes)
            _, latest_sender = parseaddr(decode_mime_header(hdr.get("From")))
            latest_sender_low = latest_sender.strip().lower()
            latest_date = _parse_date_iso(hdr.get("Date"))

            if not is_followup and latest_sender_low in own_emails:
                resolved[thr_hex.lower()] = {
                    "resolved": True,
                    "reason": f"external_reply_sent_by_user ({latest_date or 'recent'})",
                    "latest_sender": latest_sender_low,
                    "latest_uid": str(latest_uid),
                }
            elif is_followup and latest_sender_low and latest_sender_low not in own_emails:
                resolved[thr_hex.lower()] = {
                    "resolved": True,
                    "reason": f"counterparty_replied ({latest_sender_low})",
                    "latest_sender": latest_sender_low,
                    "latest_uid": str(latest_uid),
                }
        return resolved
    finally:
        _safe_close(conn)


def verify_imap_login(account: EmailAccountConfig, cfg: AppConfig) -> dict[str, Any]:
    """Read-only connectivity check for doctor diagnostics."""
    conn = _open_imap(account, cfg, timeout=10)
    try:
        special = discover_special_folders(conn)
        typ, data = conn.select("INBOX", readonly=True)
        msg_count = int(data[0]) if typ == "OK" and data and data[0] else 0
        return {
            "ok": True,
            "account": account.email,
            "inbox_messages": msg_count,
            "drafts_folder": special.get(r"\Drafts", "[Gmail]/Drafts"),
        }
    finally:
        _safe_close(conn)
