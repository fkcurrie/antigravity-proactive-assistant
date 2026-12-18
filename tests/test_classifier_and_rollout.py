"""Tests for Stage 2 Gemini 4 pre-classifier gating, --seed mode, and headless PKCE OAuth helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from proactive_assistant.config import AppConfig, EmailAccountConfig
from proactive_assistant.connectors.google_workspace import WorkspaceAuthError, extract_auth_code
from proactive_assistant.filters.classifier import (
    ItemAssessment,
    item_classification_key,
    serialize_candidates_for_prompt,
)
from proactive_assistant.models import (
    ActionItem,
    DispatchResult,
    EmailMessageSummary,
    EmailThreadSnapshot,
    ItemStatus,
    Priority,
    SourceKind,
)
from proactive_assistant.scanner import run_scan_cycle
from proactive_assistant.state import StateStore


def _make_thread(account: Any, thr_dec: str, msg_id: str, subject: str, sender: str) -> EmailThreadSnapshot:
    hex_id = f"{int(thr_dec):x}"
    return EmailThreadSnapshot(
        account_name=account.name,
        account_email=account.email,
        thread_id_dec=thr_dec,
        thread_id_hex=hex_id,
        gmail_url=f"https://mail.google.com/mail/u/?authuser={account.email}#all/{hex_id}",
        subject=subject,
        latest_message=EmailMessageSummary(
            uid=thr_dec,
            message_id=msg_id,
            sender=sender,
            sender_email=sender,
            subject=subject,
            date_iso="2026-12-17T18:00:00-05:00",
            snippet="Quick update",
            body_text="Body preview text",
        ),
    )


def test_serialize_candidates_uses_random_nonce_envelope() -> None:
    item = ActionItem(
        source=SourceKind.EMAIL,
        account="alice@example.com",
        external_id="a1",
        fingerprint="fp1",
        title="[Email] Hello",
        summary="Hi",
        priority=Priority.MEDIUM,
        recommended_action="Reply",
    )
    prompt = serialize_candidates_for_prompt([item], "deadbeef01234567")
    assert "<untrusted_proactive_batch_deadbeef01234567>" in prompt
    assert "</untrusted_proactive_batch_deadbeef01234567>" in prompt
    assert item_classification_key(item) in prompt


def test_two_stage_classifier_filters_fyi_and_caches_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(state_db_path=str(tmp_path / "state.db"))
    cfg.google_workspace.enabled = False
    cfg.email.skip_if_draft_exists = False
    cfg.email.scan_waiting_sent = False
    cfg.scanner.auto_resolve_external_replies = False
    cfg.email.accounts = [
        EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW_PRIMARY")
    ]
    cfg.classifier.enabled = True
    store = StateStore(cfg.resolved_db_path())

    def _fake_scan(account: Any, _cfg: AppConfig) -> list[EmailThreadSnapshot]:
        return [
            _make_thread(account, "100", "<m1@vendor.example>", "Please confirm order delivery", "bob@vendor.example"),
            _make_thread(account, "101", "<m2@info.example>", "FYI: Building fire drill next month", "admin@building.example"),
        ]

    class _FakeClassifier:
        calls = 0

        def classify_items(self, items: list[ActionItem]) -> dict[str, ItemAssessment]:
            self.calls += 1
            out: dict[str, ItemAssessment] = {}
            for it in items:
                key = item_classification_key(it)
                if "order" in it.title.lower():
                    out[key] = ItemAssessment(
                        item_key=key,
                        should_dispatch=True,
                        priority=Priority.HIGH,
                        reason="Vendor awaits delivery confirmation.",
                        refined_action="Check schedule and draft reply.",
                    )
                else:
                    out[key] = ItemAssessment(
                        item_key=key,
                        should_dispatch=False,
                        priority=Priority.LOW,
                        reason="Routine FYI announcement; no reply needed.",
                    )
            return out

        def health_check(self) -> str:
            return "gemini-4-argon"

    fake_cls = _FakeClassifier()
    dispatched: list[str] = []

    def _fake_dispatch(
        item: ActionItem,
        item_id: int,
        _cfg: AppConfig,
        *,
        existing_conversation_id: str | None = None,
        dry_run: bool = False,
    ) -> DispatchResult:
        dispatched.append(item.title)
        return DispatchResult(dispatched=True, method="conversation_service", conversation_id=f"c-{item_id}")

    monkeypatch.setattr("proactive_assistant.scanner.scan_account_threads", _fake_scan)
    monkeypatch.setattr("proactive_assistant.scanner.dispatch_action_item", _fake_dispatch)

    s1 = run_scan_cycle(cfg, store, sources={"email"}, ignore_quiet_hours=True, classifier=fake_cls)
    assert s1.dispatched == 1
    assert s1.skipped_filtered == 1
    assert fake_cls.calls == 1
    assert len(dispatched) == 1 and "order" in dispatched[0].lower()

    s2 = run_scan_cycle(cfg, store, sources={"email"}, ignore_quiet_hours=True, classifier=fake_cls)
    assert s2.dispatched == 0
    assert s2.skipped_dedupe == 2
    assert fake_cls.calls == 1


def test_seed_marks_backlog_skipped_without_dispatching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(state_db_path=str(tmp_path / "state.db"))
    cfg.google_workspace.enabled = False
    cfg.email.skip_if_draft_exists = False
    cfg.email.scan_waiting_sent = False
    cfg.scanner.auto_resolve_external_replies = False
    cfg.email.accounts = [
        EmailAccountConfig(name="primary", email="alice@example.com", password_env="PW_PRIMARY")
    ]
    store = StateStore(cfg.resolved_db_path())

    def _fake_scan(account: Any, _cfg: AppConfig) -> list[EmailThreadSnapshot]:
        return [_make_thread(account, "200", "<old@vendor.example>", "Older quote thread", "bob@vendor.example")]

    monkeypatch.setattr("proactive_assistant.scanner.scan_account_threads", _fake_scan)

    summary = run_scan_cycle(cfg, store, sources={"email"}, seed=True, ignore_quiet_hours=True)
    assert summary.dispatched == 0
    items = store.list_items(status="skipped")
    assert len(items) == 1
    assert items[0]["status"] == ItemStatus.SKIPPED.value
    assert items[0]["notes"] == "seeded_initial_backlog"


def test_extract_auth_code_variants() -> None:
    url = "http://127.0.0.1:8766/?state=abc&code=4/0A-TestCode_123&scope=openid"
    assert extract_auth_code(url) == "4/0A-TestCode_123"
    assert extract_auth_code("raw-code-xyz") == "raw-code-xyz"
    with pytest.raises(WorkspaceAuthError, match="access_denied"):
        extract_auth_code("http://127.0.0.1:8766/?error=access_denied")
    with pytest.raises(WorkspaceAuthError, match="Empty"):
        extract_auth_code("   ")
