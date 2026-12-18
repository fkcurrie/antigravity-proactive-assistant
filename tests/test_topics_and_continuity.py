"""Tests for generic topic routing, sidebar conversationGroupId assignment, and per-thread continuation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from proactive_assistant.config import AppConfig, TopicRule
from proactive_assistant.dispatcher import dispatch_action_item
from proactive_assistant.filters.topics import classify_topic_deterministic, resolve_topic_slug
from proactive_assistant.models import ActionItem, Priority, SourceKind
from proactive_assistant.state import StateStore


def _item(
    *,
    source: SourceKind = SourceKind.EMAIL,
    title: str = "[Email] Test",
    sender_email: str = "bob@vendor.example",
    body: str = "",
    topic: str = "general",
) -> ActionItem:
    return ActionItem(
        source=source,
        account="alice@example.com",
        external_id="thr-1",
        fingerprint="fp-1",
        title=title,
        summary=body[:120],
        priority=Priority.HIGH,
        topic=topic,
        recommended_action="Research and stage draft",
        context={"sender_email": sender_email, "body_preview": body},
    )


def test_generic_and_custom_topic_classification() -> None:
    cfg = AppConfig()

    assert (
        classify_topic_deterministic(
            _item(title="[Email] Invoice #4021 due Friday", sender_email="billing@vendor.example"), cfg
        )
        == "finance-bills"
    )
    assert (
        classify_topic_deterministic(
            _item(title="[Email] Home insurance policy renewal", sender_email="broker@insure.example"), cfg
        )
        == "home-personal"
    )
    assert (
        classify_topic_deterministic(
            _item(title="[Email] Q3 Roadmap design doc review", sender_email="carol@company.example"), cfg
        )
        == "work-projects"
    )
    assert (
        classify_topic_deterministic(
            _item(source=SourceKind.CALENDAR, title="[Calendar Prep] Client Kickoff"), cfg
        )
        == "meetings-prep"
    )

    # Custom user-defined topic rule overrides generic keywords cleanly
    cfg.scanner.topics.insert(
        0, TopicRule(slug="client-acme", sender_domains=["acme.example"], keywords=["acme"])
    )
    assert (
        resolve_topic_slug(
            _item(title="[Email] Invoice from Acme", sender_email="ops@acme.example"),
            cfg,
            classifier_topic="finance-bills",
        )
        == "client-acme"
    )
    assert (
        resolve_topic_slug(_item(title="[Email] Quick hello"), cfg, classifier_topic="unknown-slug")
        == "general"
    )


def test_dispatch_assigns_topic_group_and_continues_existing_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(req: Any, timeout: int = 20) -> _FakeResp:
        method = req.full_url.rsplit("/", 1)[-1]
        body = json.loads(req.data.decode("utf-8"))
        calls.append((method, body))
        if method == "CreateConversation":
            return _FakeResp({"conversation": {"id": "conv-new-1"}})
        if method == "GetConversation":
            return _FakeResp({"id": body["conversationId"], "annotations": {"archived": False}})
        return _FakeResp({})

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:42424")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-tok")
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    item = _item(
        title="[Email] Q3 Roadmap Proposal",
        sender_email="carol@studio.example",
        topic="work-projects",
    )
    res_new = dispatch_action_item(item, 10, AppConfig())
    assert res_new.dispatched is True
    assert res_new.conversation_id == "conv-new-1"
    assert calls[0][0] == "CreateConversation"
    assert "topic:work-projects" in calls[0][1]["tags"]
    assert calls[1][0] == "UpdateConversation"
    assert calls[1][1]["annotations"]["conversationGroupId"] == "work-projects"

    continued_cmds: list[list[str]] = []

    class _FakeProc:
        returncode = 0
        stdout = "{}"
        stderr = ""

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        continued_cmds.append(cmd)
        return _FakeProc()

    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", "/usr/bin/fake-ls")
    monkeypatch.setattr("subprocess.run", _fake_run)

    res_cont = dispatch_action_item(item, 10, AppConfig(), existing_conversation_id="conv-new-1")
    assert res_cont.dispatched is True
    assert res_cont.method == "agentapi_continue"
    assert res_cont.conversation_id == "conv-new-1"
    assert continued_cmds and "send-message" in continued_cmds[0]
    assert "conv-new-1" in continued_cmds[0]


def test_state_persists_and_filters_topic(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    _, id1 = store.upsert_if_changed(_item(title="[Email] Roadmap Review", topic="work-projects"))
    item2 = _item(title="[Email] Invoice #4021", topic="finance-bills").model_copy(
        update={"external_id": "thr-2", "fingerprint": "fp-2"}
    )
    _, id2 = store.upsert_if_changed(item2)

    work = store.list_items(topic="work-projects")
    assert [r["id"] for r in work] == [id1]
    assert work[0]["topic"] == "work-projects"

    fin = store.list_items(topic="finance-bills")
    assert [r["id"] for r in fin] == [id2]


def test_agentapi_extracts_plain_text_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    from proactive_assistant.dispatcher import dispatch_via_agentapi

    class _FakeProc:
        returncode = 0
        stdout = "Started conversation 91cf00f1-2bd1-493e-92ce-0ebe120d4358\n"
        stderr = ""

    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", "/usr/bin/fake-ls")
    monkeypatch.setattr("subprocess.run", lambda *_a, **_kw: _FakeProc())
    res = dispatch_via_agentapi(title="Test", prompt="Hi", model="pro", project_id="proj-1")
    assert res.dispatched is True
    assert res.conversation_id == "91cf00f1-2bd1-493e-92ce-0ebe120d4358"
