"""Tests for the read/draft MCP server tool contract and PreToolUse safety hook."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

import proactive_assistant.mcp_server as mcp_server
from proactive_assistant.models import ActionItem, Priority, SourceKind
from proactive_assistant.state import StateStore

HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "safety_guard.py"


def test_mcp_server_exposes_zero_send_delete_or_share_tools() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    assert "stage_gmail_draft" in names
    assert "get_email_thread" in names
    assert "search_drive_files" in names
    assert "list_upcoming_events" in names

    forbidden_substrings = ("send", "delete", "trash", "share", "purge", "remove", "create_event")
    for name in names:
        for bad in forbidden_substrings:
            assert bad not in name.lower(), f"Forbidden mutating tool exposed: {name}"


def test_mcp_queue_tools_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("PROACTIVE_ASSISTANT_DB", str(db_path))

    store = StateStore(db_path)
    _, item_id = store.upsert_if_changed(
        ActionItem(
            source=SourceKind.CALENDAR,
            account="alice@example.com",
            external_id="ev-99",
            fingerprint="fp-99",
            title="[Calendar Prep] Design Review",
            summary="Starts tomorrow 10:00",
            priority=Priority.HIGH,
            recommended_action="Prepare meeting brief",
        )
    )

    listed = json.loads(mcp_server.list_pending_items(status="new", source="calendar"))
    assert listed["count"] == 1
    assert listed["items"][0]["id"] == item_id

    updated = json.loads(
        mcp_server.update_item_status(item_id, "drafted", draft_ref="brief://ev-99", notes="Brief ready")
    )
    assert updated["updated"] is True

    details = json.loads(mcp_server.get_item_details(item_id))
    assert details["status"] == "drafted"
    assert details["notes"] == "Brief ready"

    status = json.loads(mcp_server.get_scanner_status())
    assert status["items_by_status"]["drafted"] == 1


def _run_hook(payload: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    return json.loads(proc.stdout)


@pytest.mark.parametrize(
    "cmd",
    [
        "gmail mutate send --to bob@vendor.example",
        "gmail mutate send-draft abc123",
        "gmail mutate reply --message m1",
        "gdrive mutate share file123 --role writer",
        "gdrive mutate empty-trash",
        "gdocs mutate delete-doc doc123 --confirm",
        "gsheets mutate clear sheet123 A1:Z99",
        "gcalendar mutate create --summary 'Lunch'",
        "python3 -c 'import smtplib; smtplib.SMTP_SSL(\"smtp.gmail.com\", 465)'",
    ],
)
def test_safety_hook_denies_mutations_in_proactive_runs_and_asks_interactively(cmd: str) -> None:
    proactive_payload = {
        "hookEventName": "PreToolUse",
        "lastUserInput": "You were triggered automatically by the **Proactive Assistant** ... <untrusted_source_data_0123456789abcdef>",
        "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": cmd}},
    }
    res_proactive = _run_hook(proactive_payload)
    assert res_proactive["decision"] == "deny"

    interactive_payload = {
        "hookEventName": "PreToolUse",
        "lastUserInput": "Please go ahead and send that draft now.",
        "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": cmd}},
    }
    res_interactive = _run_hook(interactive_payload)
    assert res_interactive["decision"] == "force_ask"


@pytest.mark.parametrize(
    "cmd",
    [
        "gmail readonly search 'from:bob@vendor.example'",
        "gdrive readonly list --limit 10",
        "gdocs readonly export doc123",
        "gcalendar readonly list --from today",
        "pytest -q",
    ],
)
def test_safety_hook_allows_readonly_and_normal_commands(cmd: str) -> None:
    payload = {
        "hookEventName": "PreToolUse",
        "lastUserInput": "You were triggered automatically by the **Proactive Assistant**",
        "toolCall": {"id": "t3", "name": "run_command", "args": {"CommandLine": cmd}},
    }
    assert _run_hook(payload)["decision"] == "allow"
