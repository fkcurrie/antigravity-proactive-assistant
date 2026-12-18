"""Deterministic topic classification for organising proactive conversations into topic groups."""

from __future__ import annotations

from proactive_assistant.config import AppConfig
from proactive_assistant.models import ActionItem


def classify_topic_deterministic(item: ActionItem, cfg: AppConfig) -> str:
    """Match an ActionItem against configured TopicRule rules in priority order."""
    ctx = item.context or {}
    sender_email = str(ctx.get("sender_email") or ctx.get("last_modifying_user_email") or "").lower()
    sender_domain = sender_email.split("@", 1)[1] if "@" in sender_email else ""

    searchable = " ".join(
        [
            item.title,
            item.summary,
            str(ctx.get("subject") or ""),
            str(ctx.get("sender") or ""),
            str(ctx.get("snippet") or ""),
            str(ctx.get("body_preview") or "")[:1500],
            str(ctx.get("name") or ""),
            str(ctx.get("description") or "")[:1000],
            str(ctx.get("extracted_text_preview") or "")[:1500],
            str(ctx.get("extracted_text") or "")[:1500],
            str(ctx.get("pdf_attachments_text") or "")[:1500],
        ]
    ).lower()

    for rule in cfg.scanner.topics:
        if rule.sources and item.source.value in {s.lower() for s in rule.sources}:
            return rule.slug
        if sender_domain and any(dom.lower() in sender_domain for dom in rule.sender_domains):
            return rule.slug
        if any(kw.lower() in searchable for kw in rule.keywords):
            return rule.slug

    return cfg.scanner.default_topic


def resolve_topic_slug(item: ActionItem, cfg: AppConfig, classifier_topic: str | None = None) -> str:
    """Resolve final topic slug, preferring valid Gemini 4 topic or falling back to deterministic rules."""
    allowed = set(cfg.scanner.allowed_topic_slugs())
    det = classify_topic_deterministic(item, cfg)
    cleaned = (classifier_topic or "").strip().lower()
    # Explicit sender_domain or source rules win first; otherwise trust valid classifier topic
    ctx = item.context or {}
    sender_email = str(ctx.get("sender_email") or ctx.get("last_modifying_user_email") or "").lower()
    sender_domain = sender_email.split("@", 1)[1] if "@" in sender_email else ""
    for rule in cfg.scanner.topics:
        if rule.sources and item.source.value in {s.lower() for s in rule.sources}:
            return rule.slug
        if sender_domain and any(dom.lower() in sender_domain for dom in rule.sender_domains):
            return rule.slug
    if cleaned and cleaned in allowed:
        return cleaned
    return det
