"""Opt-in local drop-folder scanner for PDFs, invoices, permits, and text notes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from proactive_assistant.config import AppConfig, expand_user_path
from proactive_assistant.models import LocalFileItem
from proactive_assistant.pdf_extract import extract_pdf_text_from_path


def scan_local_drop_folders(cfg: AppConfig) -> list[LocalFileItem]:
    """Scan configured opt-in local folders for recently added PDFs or text files."""
    local_cfg = cfg.local_drop
    if not local_cfg.enabled or not local_cfg.watch_dirs:
        return []

    cutoff_ts = (datetime.now(UTC) - timedelta(hours=local_cfg.lookback_hours)).timestamp()
    allowed_exts = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in local_cfg.extensions}

    candidates: list[tuple[float, LocalFileItem]] = []
    seen_paths: set[str] = set()

    for raw_dir in local_cfg.watch_dirs:
        folder = expand_user_path(raw_dir)
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.suffix.lower() not in allowed_exts:
                continue
            resolved = str(entry.resolve())
            if resolved in seen_paths:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff_ts or st.st_size <= 0 or st.st_size > local_cfg.max_file_bytes:
                continue
            seen_paths.add(resolved)

            used_ocr = False
            if entry.suffix.lower() == ".pdf":
                preview, used_ocr = extract_pdf_text_from_path(entry, max_pages=6, max_chars=8000)
            else:
                try:
                    preview = entry.read_text(encoding="utf-8", errors="replace")[:8000].strip()
                except OSError:
                    preview = ""

            candidates.append(
                (
                    st.st_mtime,
                    LocalFileItem(
                        path=resolved,
                        name=entry.name,
                        size_bytes=st.st_size,
                        modified_iso=datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
                        content_preview=preview,
                        used_ocr=used_ocr,
                    ),
                )
            )

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in candidates[: local_cfg.max_files]]
