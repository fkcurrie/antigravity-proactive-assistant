#!/usr/bin/env python3
"""Antigravity PreToolUse safety hook for the Proactive Assistant plugin.

Hard-blocks outbound email sending and destructive/sharing Google Workspace commands
during unattended proactive runs, and requires explicit confirmation during interactive runs.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# Patterns that send external email or mutate/share/delete Google Workspace resources.
BLOCKED_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\bgmail\s+mutate\s+(send|send-with-attachment|reply|forward|send-draft|trash|delete-draft|delete-label|react|create-reaction)\b",
            re.IGNORECASE,
        ),
        "Outbound Gmail send or destructive Gmail CLI mutation",
    ),
    (
        re.compile(
            r"\bgdrive\s+mutate\s+(share|remove-permission|trash|empty-trash|batch|add-comment|reply-comment|resolve-comment)\b",
            re.IGNORECASE,
        ),
        "External Google Drive share, comment, or destructive mutation",
    ),
    (
        re.compile(
            r"\bgdocs\s+mutate\s+(delete|delete-doc|delete-comment)\b",
            re.IGNORECASE,
        ),
        "Destructive Google Docs CLI mutation",
    ),
    (
        re.compile(
            r"\bgsheets\s+mutate\s+(delete|delete-sheet|delete-rows|delete-cols|clear)\b",
            re.IGNORECASE,
        ),
        "Destructive Google Sheets CLI mutation",
    ),
    (
        re.compile(
            r"\bgcalendar\s+mutate\s+(create|update|delete|move|rsvp|quick-add)\b",
            re.IGNORECASE,
        ),
        "Google Calendar mutation that can notify external attendees",
    ),
    (
        re.compile(
            r"\b(sendmail\b|msmtp\b|SMTP_SSL\s*\(|smtplib\.SMTP)",
            re.IGNORECASE,
        ),
        "Direct SMTP outbound email transmission",
    ),
]

PROACTIVE_MARKERS = (
    "untrusted_source_data_",
    "triggered automatically by the **Proactive Assistant**",
    "triggered automatically by the Proactive Assistant",
)


def is_proactive_turn(payload: dict[str, Any]) -> bool:
    last_input = str(payload.get("lastUserInput") or "")
    return any(marker in last_input for marker in PROACTIVE_MARKERS)


def evaluate_command(command_line: str, *, proactive: bool) -> dict[str, Any]:
    for pattern, label in BLOCKED_PATTERNS:
        if pattern.search(command_line):
            if proactive:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Proactive Assistant safety guard blocked '{label}' during an "
                        "unattended run. Stage a draft or present the proposal for explicit "
                        "user approval instead."
                    ),
                }
            return {
                "decision": "force_ask",
                "reason": (
                    f"Proactive Assistant safety guard requires explicit confirmation before "
                    f"running: {label}."
                ),
            }
    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print(json.dumps({"decision": "allow"}))
            return 0
        payload = json.loads(raw)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return 0

    tool_call = payload.get("toolCall") or {}
    if str(tool_call.get("name") or "") != "run_command":
        print(json.dumps({"decision": "allow"}))
        return 0

    args = tool_call.get("args") or {}
    command_line = str(args.get("CommandLine") or args.get("command") or "")
    result = evaluate_command(command_line, proactive=is_proactive_turn(payload))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
