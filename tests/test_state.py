"""Tests for SQLite WAL state persistence, deduplication, lifecycle transitions, and config helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from proactive_assistant.config import AppConfig, load_config, save_config
from proactive_assistant.models import ActionItem, ItemStatus, Priority, ScanSummary, SourceKind
from proactive_assistant.state import StateStore


def _make_item(fingerprint: str = "fp-1", title: str = "[Email] Quote follow-up") -> ActionItem:
    return ActionItem(
        source=SourceKind.EMAIL,
        account="alice@example.com",
        external_id="1a2b3c4d",
        fingerprint=fingerprint,
        title=title,
        summary="From Bob — please confirm Tuesday",
        priority=Priority.HIGH,
        recommended_action="Stage reply draft",
        url="https://mail.google.com/mail/u/?authuser=alice@example.com#all/1a2b3c4d",
        context={"sender_email": "bob@vendor.example"},
    )


def test_upsert_dedupe_and_fingerprint_change(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")

    is_new, item_id = store.upsert_if_changed(_make_item("fp-1"))
    assert is_new is True
    assert item_id > 0

    is_new_again, same_id = store.upsert_if_changed(_make_item("fp-1"))
    assert is_new_again is False
    assert same_id == item_id

    store.mark_dispatched(item_id, "conv-123", notes="sent to ConversationService")
    assert store.count_dispatches_since(hours=24) == 1

    is_changed, updated_id = store.upsert_if_changed(_make_item("fp-2", "[Email] Quote follow-up (updated)"))
    assert is_changed is True
    assert updated_id == item_id

    fetched = store.get_item(item_id)
    assert fetched is not None
    assert fetched["status"] == ItemStatus.NEW.value
    assert fetched["fingerprint"] == "fp-2"
    assert fetched["context"]["sender_email"] == "bob@vendor.example"


def test_update_status_run_history_and_config_roundtrip(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    _, item_id = store.upsert_if_changed(_make_item("fp-1"))

    ok = store.update_status(
        item_id,
        ItemStatus.DRAFTED,
        draft_ref="https://mail.google.com/mail/u/?authuser=alice@example.com#all/1a2b3c4d",
        notes="Staged threaded reply draft",
    )
    assert ok is True

    items = store.list_items(status="drafted", source="email")
    assert len(items) == 1
    assert items[0]["draft_ref"].endswith("#all/1a2b3c4d")

    now = datetime.now(UTC)
    store.record_run(
        ScanSummary(
            started_at=now,
            finished_at=now,
            dry_run=False,
            scanned_counts={"email": 5, "drive": 2, "calendar": 1},
            new_actionable=1,
            dispatched=1,
        )
    )
    runs = store.recent_runs(limit=5)
    assert len(runs) == 1
    assert runs[0]["scanned"]["email"] == 5

    store.set_checkpoint("drive_cursor", "token-xyz")
    assert store.get_checkpoint("drive_cursor") == "token-xyz"

    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig(timezone="America/New_York")
    save_config(cfg, cfg_path)
    loaded, _ = load_config(cfg_path)
    assert loaded.timezone == "America/New_York"
