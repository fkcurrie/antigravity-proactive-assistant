"""Standalone strictly read-only Google Drive, Docs, Sheets, and Calendar connector."""

from __future__ import annotations

import json
import os
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from proactive_assistant.config import AppConfig, atomic_write_secret
from proactive_assistant.models import (
    CalendarAttendee,
    CalendarPrepItem,
    DriveActivityItem,
    DriveCommentInfo,
)
from proactive_assistant.pdf_extract import extract_pdf_text_from_bytes

os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

HEADLESS_REDIRECT_URI = "http://127.0.0.1:8766"

READONLY_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/documents.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"
PDF_MIME = "application/pdf"


class WorkspaceAuthError(RuntimeError):
    """Raised when standalone Google Workspace OAuth credentials are missing or expired."""


def load_readonly_credentials(cfg: AppConfig) -> Credentials:
    """Load and transparently refresh standalone read-only Google Workspace OAuth credentials."""
    token_path = cfg.resolved_token_path()
    if not token_path.exists():
        raise WorkspaceAuthError(
            f"Google Workspace token not found at {token_path}. "
            "Run: proactive-assistant auth-google"
        )
    creds = Credentials.from_authorized_user_file(str(token_path), READONLY_SCOPES)
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            atomic_write_secret(token_path, creds.to_json())
        except RefreshError as exc:
            raise WorkspaceAuthError(
                f"Google Workspace OAuth token expired/revoked ({exc}). "
                "Re-authorise with: proactive-assistant auth-google"
            ) from exc
    if not creds.valid:
        raise WorkspaceAuthError(
            "Google Workspace credentials are invalid. Run: proactive-assistant auth-google"
        )
    return creds


def _pending_oauth_path(token_path: Path) -> Path:
    return token_path.parent / f".pending_{token_path.stem}.json"


def extract_auth_code(raw_input: str) -> str:
    """Extract OAuth authorisation code from a full redirect URL or raw code string."""
    cleaned = raw_input.strip()
    if not cleaned:
        raise WorkspaceAuthError("Empty authorisation response.")
    if cleaned.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(cleaned)
        params = urllib.parse.parse_qs(parsed.query)
        if "error" in params:
            raise WorkspaceAuthError(f"Google OAuth returned error: {params['error'][0]}")
        codes = params.get("code")
        if not codes or not codes[0]:
            raise WorkspaceAuthError("Redirect URL does not contain a 'code' query parameter.")
        return codes[0]
    return cleaned


def start_headless_oauth(
    cfg: AppConfig,
    *,
    client_secret_override: Path | None = None,
) -> str:
    """Generate a remote/SSH-friendly PKCE OAuth consent URL and persist code_verifier (0600)."""
    secret_path = client_secret_override or cfg.resolved_client_secret_path()
    if not secret_path.exists():
        raise WorkspaceAuthError(
            f"OAuth client secret not found at {secret_path}. "
            "Place a Google Cloud Desktop OAuth client JSON there or pass --client-secret."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), READONLY_SCOPES)
    flow.redirect_uri = HEADLESS_REDIRECT_URI
    auth_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        login_hint=cfg.google_workspace.account_email,
    )
    pending = {
        "expected_email": cfg.google_workspace.account_email,
        "state": state,
        "code_verifier": flow.code_verifier,
        "redirect_uri": HEADLESS_REDIRECT_URI,
    }
    atomic_write_secret(_pending_oauth_path(cfg.resolved_token_path()), json.dumps(pending) + "\n")
    return auth_url


def finish_headless_oauth(
    cfg: AppConfig,
    redirect_url_or_code: str,
    *,
    client_secret_override: Path | None = None,
) -> tuple[Path, str]:
    """Complete a pending remote/SSH PKCE OAuth flow, verify account identity, and save token (0600)."""
    secret_path = client_secret_override or cfg.resolved_client_secret_path()
    if not secret_path.exists():
        raise WorkspaceAuthError(f"OAuth client secret not found at {secret_path}.")

    token_path = cfg.resolved_token_path()
    pending_path = _pending_oauth_path(token_path)
    if not pending_path.is_file():
        raise WorkspaceAuthError(
            "No pending OAuth session found. Run: proactive-assistant auth-google --print-url"
        )
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    code = extract_auth_code(redirect_url_or_code)

    flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), READONLY_SCOPES)
    flow.redirect_uri = str(pending.get("redirect_uri") or HEADLESS_REDIRECT_URI)
    flow.code_verifier = pending.get("code_verifier")
    flow.fetch_token(code=code)
    creds = flow.credentials

    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    about = drive.about().get(fields="user(emailAddress)").execute()
    actual_email = str((about.get("user") or {}).get("emailAddress") or "").strip()
    expected = cfg.google_workspace.account_email.strip()
    if expected and actual_email and actual_email.lower() != expected.lower():
        raise WorkspaceAuthError(
            f"OAuth completed for '{actual_email}', expected '{expected}'. Token was NOT saved."
        )

    atomic_write_secret(token_path, creds.to_json() + "\n")
    pending_path.unlink(missing_ok=True)
    return token_path, actual_email


def run_oauth_flow(
    cfg: AppConfig,
    *,
    client_secret_override: Path | None = None,
    port: int = 8766,
    open_browser: bool = True,
) -> Path:
    """Authorise read-only Google Drive/Docs/Sheets/Calendar scopes and persist token (0600)."""
    secret_path = client_secret_override or cfg.resolved_client_secret_path()
    if not secret_path.exists():
        raise WorkspaceAuthError(
            f"OAuth client secret not found at {secret_path}. "
            "Place a Google Cloud Desktop OAuth client JSON there or pass --client-secret."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), READONLY_SCOPES)
    creds = flow.run_local_server(
        host="localhost",
        port=port,
        open_browser=open_browser,
        access_type="offline",
        prompt="consent",
    )
    token_path = cfg.resolved_token_path()
    atomic_write_secret(token_path, creds.to_json())
    return token_path


def _resolve_drop_folder_ids(service: Any, cfg: AppConfig) -> set[str]:
    """Resolve explicit drop_folder_ids plus any Drive folders matching drop_folder_names."""
    ids: set[str] = {fid.strip() for fid in cfg.google_workspace.drive.drop_folder_ids if fid.strip()}
    for name in cfg.google_workspace.drive.drop_folder_names:
        clean = name.strip().replace("'", "\\'")
        if not clean:
            continue
        try:
            resp = (
                service.files()
                .list(
                    q=f"trashed = false and mimeType = '{GOOGLE_FOLDER_MIME}' and name = '{clean}'",
                    pageSize=5,
                    fields="files(id)",
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            for f in resp.get("files", []):
                if f.get("id"):
                    ids.add(f["id"])
        except Exception:
            continue
    return ids


def scan_drive_activity(cfg: AppConfig) -> list[DriveActivityItem]:
    """Read-only scan of recently modified/shared Drive files, meeting notes, drop folders, and comments."""
    creds = load_readonly_credentials(cfg)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    cutoff = (datetime.now(UTC) - timedelta(hours=cfg.google_workspace.drive.lookback_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    drop_folder_ids = _resolve_drop_folder_ids(service, cfg)

    q_parts = [
        "trashed = false",
        f"mimeType != '{GOOGLE_FOLDER_MIME}'",
        f"(modifiedTime > '{cutoff}' or sharedWithMe = true)",
    ]
    query = " and ".join(q_parts)

    resp = (
        service.files()
        .list(
            q=query,
            pageSize=cfg.google_workspace.drive.max_files,
            orderBy="modifiedTime desc",
            fields=(
                "files(id,name,mimeType,webViewLink,modifiedTime,sharedWithMeTime,size,"
                "parents,lastModifyingUser(displayName,emailAddress),owners(emailAddress))"
            ),
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
        )
        .execute()
    )

    files_by_id: dict[str, dict[str, Any]] = {f["id"]: f for f in resp.get("files", []) if f.get("id")}

    # Also explicitly list recent items inside configured/auto-discovered drop folders
    for folder_id in drop_folder_ids:
        try:
            df_resp = (
                service.files()
                .list(
                    q=(
                        f"trashed = false and '{folder_id}' in parents "
                        f"and mimeType != '{GOOGLE_FOLDER_MIME}' and modifiedTime > '{cutoff}'"
                    ),
                    pageSize=15,
                    orderBy="modifiedTime desc",
                    fields=(
                        "files(id,name,mimeType,webViewLink,modifiedTime,sharedWithMeTime,size,"
                        "parents,lastModifyingUser(displayName,emailAddress),owners(emailAddress))"
                    ),
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            for f in df_resp.get("files", []):
                if f.get("id"):
                    files_by_id[f["id"]] = f
        except Exception:
            continue

    ignored_folders = set(cfg.google_workspace.drive.ignored_folder_ids)
    items: list[DriveActivityItem] = []

    for f in files_by_id.values():
        parents = set(f.get("parents") or [])
        if ignored_folders and parents.intersection(ignored_folders):
            continue

        modified_time = f.get("modifiedTime", "")
        shared_time = f.get("sharedWithMeTime", "")
        if modified_time < cutoff and (not shared_time or shared_time < cutoff):
            continue

        last_user = f.get("lastModifyingUser") or {}
        owners = [o.get("emailAddress", "") for o in (f.get("owners") or []) if o.get("emailAddress")]
        in_drop_folder = bool(drop_folder_ids and parents.intersection(drop_folder_ids))
        if in_drop_folder:
            trigger = "drop_folder"
        elif shared_time and shared_time >= cutoff:
            trigger = "shared_with_me"
        else:
            trigger = "modified"

        unresolved_comments: list[DriveCommentInfo] = []
        if cfg.google_workspace.drive.scan_comments:
            try:
                c_resp = (
                    service.comments()
                    .list(
                        fileId=f["id"],
                        pageSize=20,
                        includeDeleted=False,
                        fields=(
                            "comments(id,content,createdTime,modifiedTime,resolved,"
                            "quotedFileContent(value),author(displayName,emailAddress),replies(id))"
                        ),
                    )
                    .execute()
                )
                for c in c_resp.get("comments", []):
                    if c.get("resolved"):
                        continue
                    author = c.get("author") or {}
                    unresolved_comments.append(
                        DriveCommentInfo(
                            comment_id=c["id"],
                            author_name=author.get("displayName", ""),
                            author_email=author.get("emailAddress", ""),
                            content=c.get("content", ""),
                            created_time=c.get("createdTime", ""),
                            modified_time=c.get("modifiedTime", ""),
                            resolved=bool(c.get("resolved", False)),
                            quoted_text=(c.get("quotedFileContent") or {}).get("value", ""),
                            replies_count=len(c.get("replies") or []),
                        )
                    )
            except Exception:
                unresolved_comments = []

        # Extract compact text/OCR preview for drop-folder PDFs so Stage 2 Gemini 4 sees actual contents
        extracted_text = ""
        used_ocr = False
        mime = f.get("mimeType", "")
        file_size = int(f.get("size") or 0)
        if in_drop_folder and mime == PDF_MIME and 0 < file_size <= cfg.google_workspace.drive.max_pdf_bytes:
            try:
                pdf_bytes = service.files().get_media(fileId=f["id"], supportsAllDrives=True).execute()
                if isinstance(pdf_bytes, bytes):
                    extracted_text, used_ocr = extract_pdf_text_from_bytes(
                        pdf_bytes, filename=f.get("name", "document.pdf"), max_pages=6, max_chars=3000
                    )
            except Exception:
                extracted_text = ""

        items.append(
            DriveActivityItem(
                file_id=f["id"],
                name=f.get("name", "(Untitled)"),
                mime_type=mime,
                web_view_link=f.get("webViewLink", ""),
                modified_time=modified_time,
                last_modifying_user_name=last_user.get("displayName", ""),
                last_modifying_user_email=last_user.get("emailAddress", ""),
                shared_with_me_time=shared_time,
                owners=owners,
                unresolved_comments=unresolved_comments,
                trigger_reason=trigger,
                extracted_text=extracted_text,
                used_ocr=used_ocr,
            )
        )
    return items


def search_drive_files(
    cfg: AppConfig,
    query_text: str,
    *,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Read-only search of Google Drive files by name or full-text content."""
    creds = load_readonly_credentials(cfg)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    escaped = query_text.replace("'", "\\'")
    q = f"trashed = false and (name contains '{escaped}' or fullText contains '{escaped}')"
    resp = (
        service.files()
        .list(
            q=q,
            pageSize=limit,
            orderBy="modifiedTime desc",
            fields="files(id,name,mimeType,webViewLink,modifiedTime,lastModifyingUser(displayName,emailAddress))",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
        )
        .execute()
    )
    return list(resp.get("files", []))


def get_drive_file_content(
    cfg: AppConfig,
    file_id: str,
    *,
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Read-only text export of a Google Doc, Sheet (CSV), Slides (plain text), or text file."""
    creds = load_readonly_credentials(cfg)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    meta = (
        service.files()
        .get(
            fileId=file_id,
            fields="id,name,mimeType,webViewLink,modifiedTime,size",
            supportsAllDrives=True,
        )
        .execute()
    )
    mime = meta.get("mimeType", "")
    text = ""
    used_ocr = False
    if mime in (GOOGLE_DOC_MIME, GOOGLE_SLIDES_MIME):
        raw = service.files().export_media(fileId=file_id, mimeType="text/plain").execute()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    elif mime == GOOGLE_SHEET_MIME:
        raw = service.files().export_media(fileId=file_id, mimeType="text/csv").execute()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    elif mime == PDF_MIME:
        size_bytes = int(meta.get("size") or 0)
        if size_bytes > cfg.google_workspace.drive.max_pdf_bytes:
            text = (
                f"[PDF exceeds max_pdf_bytes ({size_bytes} bytes); open via {meta.get('webViewLink', '')}]"
            )
        else:
            raw = service.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
            if isinstance(raw, bytes):
                text, used_ocr = extract_pdf_text_from_bytes(
                    raw, filename=meta.get("name", "document.pdf"), max_pages=10, max_chars=max_chars + 100
                )
    elif mime.startswith("text/") or mime in {"application/json", "application/xml"}:
        raw = service.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    else:
        text = f"[Binary/non-text file ({mime}); open via {meta.get('webViewLink', '')} or inspect via gdrive plugin]"

    truncated = len(text) > max_chars
    return {
        "file_id": meta["id"],
        "name": meta.get("name", ""),
        "mime_type": mime,
        "web_view_link": meta.get("webViewLink", ""),
        "modified_time": meta.get("modifiedTime", ""),
        "used_ocr": used_ocr,
        "truncated": truncated,
        "content": text[:max_chars],
    }


def list_drive_comments(cfg: AppConfig, file_id: str, *, include_resolved: bool = False) -> list[dict[str, Any]]:
    """Read-only listing of Drive comments and replies for a file."""
    creds = load_readonly_credentials(cfg)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    resp = (
        service.comments()
        .list(
            fileId=file_id,
            pageSize=50,
            includeDeleted=False,
            fields=(
                "comments(id,content,createdTime,modifiedTime,resolved,"
                "quotedFileContent(value),author(displayName,emailAddress),"
                "replies(id,content,createdTime,author(displayName,emailAddress)))"
            ),
        )
        .execute()
    )
    out: list[dict[str, Any]] = []
    for c in resp.get("comments", []):
        if not include_resolved and c.get("resolved"):
            continue
        out.append(c)
    return out


def resolve_target_calendars(service: Any, cfg: AppConfig) -> list[tuple[str, str]]:
    """Resolve primary, explicit calendar_ids, and non-holiday subscribed calendars."""
    cal_cfg = cfg.google_workspace.calendar
    ignored_suffixes = tuple(s.lower() for s in cal_cfg.ignored_calendar_suffixes)
    seen: dict[str, str] = {}

    if cal_cfg.calendar_id:
        seen[cal_cfg.calendar_id] = cal_cfg.calendar_id
    for cid in cal_cfg.calendar_ids:
        clean = cid.strip()
        if clean:
            seen.setdefault(clean, clean)

    if cal_cfg.include_subscribed_calendars:
        try:
            resp = service.calendarList().list(minAccessRole="reader").execute()
            for entry in resp.get("items", []):
                cid = str(entry.get("id") or "").strip()
                if not cid or not entry.get("selected", True):
                    continue
                if any(cid.lower().endswith(sfx) for sfx in ignored_suffixes):
                    continue
                summary = str(entry.get("summaryOverride") or entry.get("summary") or cid)
                if entry.get("primary") and "primary" in seen:
                    # Replace generic "primary" key with canonical primary email summary
                    seen.pop("primary", None)
                seen[cid] = summary
        except Exception:
            pass

    return list(seen.items())


def scan_upcoming_calendar_events(
    cfg: AppConfig,
    *,
    lookahead_hours: int | None = None,
) -> list[CalendarPrepItem]:
    """Read-only scan of upcoming Google Calendar events across primary and shared/subscribed calendars."""
    creds = load_readonly_credentials(cfg)
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)

    cal_cfg = cfg.google_workspace.calendar
    now = datetime.now(UTC)
    time_min = (now + timedelta(minutes=cal_cfg.min_lead_minutes)).isoformat()
    time_max = (now + timedelta(hours=lookahead_hours or cal_cfg.lookahead_hours)).isoformat()

    calendars = resolve_target_calendars(service, cfg)
    events: list[CalendarPrepItem] = []
    seen_event_keys: set[tuple[str, str]] = set()

    for cal_id, cal_name in calendars:
        try:
            resp = (
                service.events()
                .list(
                    calendarId=cal_id,
                    timeMin=time_min,
                    timeMax=time_max,
                    singleEvents=True,
                    orderBy="startTime",
                    maxResults=40,
                )
                .execute()
            )
        except Exception:
            continue

        for ev in resp.get("items", []):
            if ev.get("status") == "cancelled":
                continue
            start_obj = ev.get("start") or {}
            end_obj = ev.get("end") or {}
            is_all_day = "date" in start_obj and "dateTime" not in start_obj
            start_iso = start_obj.get("dateTime") or start_obj.get("date") or ""
            end_iso = end_obj.get("dateTime") or end_obj.get("date") or ""

            dedupe_key = (str(ev.get("iCalUID") or ev["id"]), start_iso)
            if dedupe_key in seen_event_keys:
                continue
            seen_event_keys.add(dedupe_key)

            attendees = [
                CalendarAttendee(
                    email=a.get("email", ""),
                    display_name=a.get("displayName", ""),
                    response_status=a.get("responseStatus", ""),
                    is_self=bool(a.get("self", False)),
                    is_organizer=bool(a.get("organizer", False)),
                )
                for a in (ev.get("attendees") or [])
            ]
            attachments = [
                att.get("fileUrl", "")
                for att in (ev.get("attachments") or [])
                if att.get("fileUrl")
            ]

            events.append(
                CalendarPrepItem(
                    event_id=ev["id"],
                    calendar_id=cal_id,
                    calendar_name=cal_name,
                    summary=ev.get("summary", "(Untitled event)"),
                    start_iso=start_iso,
                    end_iso=end_iso,
                    html_link=ev.get("htmlLink", ""),
                    location=ev.get("location", ""),
                    description=ev.get("description", ""),
                    organizer_email=(ev.get("organizer") or {}).get("email", ""),
                    attendees=attendees,
                    attachment_urls=attachments,
                    is_all_day=is_all_day,
                )
            )

    events.sort(key=lambda e: e.start_iso)
    return events


def verify_workspace_auth(cfg: AppConfig) -> dict[str, Any]:
    """Read-only diagnostics check for standalone Google Workspace OAuth token."""
    creds = load_readonly_credentials(cfg)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    about = drive.about().get(fields="user(emailAddress,displayName)").execute()
    user = about.get("user") or {}
    return {
        "ok": True,
        "email": user.get("emailAddress", ""),
        "display_name": user.get("displayName", ""),
        "scopes": list(creds.scopes or []),
    }
