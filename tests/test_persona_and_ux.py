"""Tests for v1.4.0: persona/voice calibration, contact matching, smart titles, snooze, and quiet auto-archive."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from proactive_assistant.config import AppConfig, EmailAccountConfig, UserIdentityConfig
from proactive_assistant.dispatcher import build_proactive_prompt
from proactive_assistant.filters.classifier import ItemAssessment, item_classification_key
from proactive_assistant.mcp_server import update_item_status
from proactive_assistant.models import (
    ActionItem,
    DispatchResult,
    EmailMessageSummary,
    EmailThreadSnapshot,
    ItemStatus,
    Priority,
    SourceKind,
)
from proactive_assistant.persona import (
    ContactRule,
    ContactsDirectory,
    VoiceCalibrationOutput,
    calibrate_voice_and_contacts,
    match_contact_guidance,
    save_contacts_directory,
)
from proactive_assistant.scanner import process_due_snoozes, run_scan_cycle
from proactive_assistant.state import StateStore


def test_voice_calibration_non_destructive_merge_and_prompt_injection(tmp_path: Path) -> None:
    persona_file = tmp_path / "persona.md"
    contacts_file = tmp_path / "contacts.yaml"
    cfg = AppConfig(
        state_db_path=str(tmp_path / "state.db"),
        persona_path=str(persona_file),
        contacts_path=str(contacts_file),
        user_identity=UserIdentityConfig(name="Alice Example", emails=["alice@example.com"]),
    )

    save_contacts_directory(
        ContactsDirectory(
            standing_rules=["Ask vendors to email PDF receipts rather than posting paper mail."],
            contacts=[
                ContactRule(
                    email="robert@builder.example",
                    preferred_name="Bob",
                    tone="contractor",
                    notes="Always call him Bob, never Robert.",
                ),
                ContactRule(
                    email="friend@gmail.com",
                    domain="gmail.com",
                    preferred_name="Sam",
                    tone="family",
                ),
            ],
        ),
        contacts_file,
    )

    class _FakeSynth:
        def synthesize(self, samples: list[dict[str, str]], user_name: str) -> VoiceCalibrationOutput:
            assert len(samples) == 1
            return VoiceCalibrationOutput(
                persona_markdown="# Soul\nCalm Chief of Staff. Crisp everyday English.\n",
                suggested_contacts=[
                    ContactRule(email="robert@builder.example", preferred_name="Robert", tone="formal"),
                    ContactRule(
                        domain="broker.example",
                        tone="broker",
                        default_cc=["Partner <partner@example.com>"],
                    ),
                ],
                standing_rules=["Keep urgent vendor replies under 6 lines."],
                summary="Calibrated from Sent mail.",
            )

    res = calibrate_voice_and_contacts(
        cfg,
        samples_override=[{"to_email": "robert@builder.example", "subject": "Update", "excerpt": "Hi Bob, looks great."}],
        synthesizer=_FakeSynth(),
    )
    assert res["ok"] is True
    assert persona_file.exists()
    assert res["contacts_count"] == 3
    assert res["standing_rules_count"] == 2

    # Specific email match preserves manual rule; another @gmail.com sender must NOT inherit friend@gmail.com
    item_bob = ActionItem(
        source=SourceKind.EMAIL,
        account="alice@example.com",
        external_id="thr-1",
        fingerprint="fp-1",
        title="Builder — Site Update",
        summary="Update",
        topic="home-personal",
        recommended_action="Reply",
        context={"sender_email": "robert@builder.example"},
    )
    guidance = match_contact_guidance(item_bob, cfg)
    assert len(guidance["matched_contacts"]) == 1
    assert guidance["matched_contacts"][0]["preferred_name"] == "Bob"

    item_other_gmail = item_bob.model_copy(update={"context": {"sender_email": "stranger@gmail.com"}})
    assert "matched_contacts" not in match_contact_guidance(item_other_gmail, cfg)

    prompt = build_proactive_prompt(item_bob, 10, cfg)
    assert "Soul & Writing Voice" in prompt
    assert "Matched Relationship Memory" in prompt
    assert "Always call him Bob, never Robert." in prompt
    assert "Executive Decision Card" in prompt
    assert "Reply **send** to send as-is" in prompt
    assert "Quiet Restraint" in prompt


def test_smart_human_sidebar_title_applied_from_stage2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(
        state_db_path=str(tmp_path / "state.db"),
        user_identity=UserIdentityConfig(emails=["alice@example.com"]),
    )
    cfg.google_workspace.enabled = False
    cfg.local_drop.enabled = False
    cfg.email.skip_if_draft_exists = False
    cfg.email.scan_waiting_sent = False
    cfg.scanner.auto_resolve_external_replies = False
    cfg.email.accounts = [EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW")]
    store = StateStore(cfg.resolved_db_path())

    def _fake_scan(acc: Any, _cfg: AppConfig) -> list[EmailThreadSnapshot]:
        return [
            EmailThreadSnapshot(
                account_name=acc.name,
                account_email=acc.email,
                thread_id_dec="888",
                thread_id_hex="378",
                gmail_url="https://mail.google.com",
                subject="Re: Order Code: ORD-99881",
                latest_message=EmailMessageSummary(
                    uid="11",
                    message_id="<ord11@vendor.example>",
                    sender="Vendor <sales@vendor.example>",
                    sender_email="sales@vendor.example",
                    subject="Re: Order Code: ORD-99881",
                    body_text="Here is the revised pricing.",
                ),
            )
        ]

    class _FakeCls:
        def classify_items(self, items: list[ActionItem], **_kw: Any) -> dict[str, ItemAssessment]:
            k = item_classification_key(items[0])
            return {
                k: ItemAssessment(
                    item_key=k,
                    should_dispatch=True,
                    priority=Priority.HIGH,
                    topic="finance-bills",
                    display_title="Acme — Revised Order Quote",
                    reason="Vendor sent revised quote.",
                )
            }

        def health_check(self) -> str:
            return "gemini-4-argon"

    dispatched_titles: list[str] = []
    monkeypatch.setattr("proactive_assistant.scanner.scan_account_threads", _fake_scan)
    monkeypatch.setattr(
        "proactive_assistant.scanner.dispatch_action_item",
        lambda item, item_id, _cfg, **_kw: (
            dispatched_titles.append(item.title)
            or DispatchResult(dispatched=True, method="conversation_service", conversation_id=f"c-{item_id}")
        ),
    )

    summary = run_scan_cycle(cfg, store, sources={"email"}, ignore_quiet_hours=True, classifier=_FakeCls())
    assert summary.dispatched == 1
    assert dispatched_titles == ["Acme — Revised Order Quote"]


def test_snooze_lifecycle_and_quiet_auto_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "state.db"
    cfg = AppConfig(state_db_path=str(db_path))
    cfg_path.write_text(f"state_db_path: '{db_path}'\n", encoding="utf-8")
    store = StateStore(db_path)

    _, item_id = store.upsert_if_changed(
        ActionItem(
            source=SourceKind.EMAIL,
            account="alice@example.com",
            external_id="thr-snz",
            fingerprint="fp-snz",
            title="Vendor — Invoice #402",
            summary="Invoice due",
            topic="finance-bills",
            recommended_action="Review",
        )
    )
    store.mark_dispatched(item_id, "conv-snz-1")

    archived: list[str] = []
    monkeypatch.setenv("PROACTIVE_ASSISTANT_CONFIG", str(cfg_path))
    monkeypatch.setenv("PROACTIVE_ASSISTANT_DB", str(db_path))
    monkeypatch.setattr(
        "proactive_assistant.mcp_server.archive_conversation_if_available",
        lambda cid: archived.append(cid) or True,
    )

    raw_resp = update_item_status(item_id, "snoozed", notes="snooze:3d")
    resp = json.loads(raw_resp)
    assert resp["updated"] is True
    assert resp["status"] == "snoozed"
    assert resp["snoozed_until"] is not None
    assert resp["archived_conversation"] is True
    assert archived == ["conv-snz-1"]

    past_iso = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    store.update_status(item_id, ItemStatus.SNOOZED, snoozed_until=past_iso)

    resurfaced_ids: list[int] = []
    monkeypatch.setattr(
        "proactive_assistant.scanner.dispatch_snooze_resurface",
        lambda row, _cfg, dry_run=False: (
            resurfaced_ids.append(int(row["id"]))
            or DispatchResult(dispatched=True, method="agentapi_continue", conversation_id=row.get("conversation_id"))
        ),
    )

    count, errs = process_due_snoozes(cfg, store)
    assert count == 1
    assert errs == []
    assert resurfaced_ids == [item_id]

    row = store.get_item(item_id)
    assert row is not None
    assert row["status"] == ItemStatus.DISPATCHED.value
    assert row["snoozed_until"] is None
