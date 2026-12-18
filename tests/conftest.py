"""Global pytest fixtures ensuring tests never inherit ambient config/DB env vars."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROACTIVE_ASSISTANT_DB", raising=False)
    monkeypatch.delenv("PROACTIVE_ASSISTANT_CONFIG", raising=False)
