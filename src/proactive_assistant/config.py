"""Standalone configuration, secure directory helpers, and .env secret resolution."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX platforms
    pwd = None  # type: ignore[assignment]


def canonical_user_home() -> Path:
    """Resolve the user's real home directory even inside split-HOME daemon profiles."""
    home = Path.home()
    if pwd is not None and home.name == ".gemini-remote-home":
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    return home


def expand_user_path(raw: str | Path) -> Path:
    text = str(raw)
    if text == "~":
        return canonical_user_home()
    if text.startswith("~/"):
        return canonical_user_home() / text[2:]
    return Path(text).expanduser()


DEFAULT_CONFIG_DIR = canonical_user_home() / ".config" / "agy-proactive-assistant"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_ENV_PATH = DEFAULT_CONFIG_DIR / ".env"
DEFAULT_PERSONA_PATH = DEFAULT_CONFIG_DIR / "persona.md"
DEFAULT_CONTACTS_PATH = DEFAULT_CONFIG_DIR / "contacts.yaml"
DEFAULT_DB_PATH = canonical_user_home() / ".local" / "share" / "agy-proactive-assistant" / "state.db"


class UserIdentityConfig(BaseModel):
    name: str = ""
    emails: list[str] = Field(default_factory=list)
    mention_aliases: list[str] = Field(default_factory=list)

    def own_emails_lower(self) -> set[str]:
        return {e.strip().lower() for e in self.emails if e.strip()}


class TopicRule(BaseModel):
    slug: str
    keywords: list[str] = Field(default_factory=list)
    sender_domains: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


def default_topic_rules() -> list[TopicRule]:
    return [
        TopicRule(
            slug="meetings-prep",
            sources=["calendar"],
        ),
        TopicRule(
            slug="home-personal",
            keywords=[
                "insurance",
                "policy",
                "claim",
                "renovation",
                "contractor",
                "permit",
                "repair",
                "appointment",
                "school",
                "tuition",
                "travel",
                "flight",
                "hotel",
            ],
        ),
        TopicRule(
            slug="work-projects",
            keywords=[
                "project",
                "proposal",
                "deliverable",
                "milestone",
                "roadmap",
                "pull request",
                "release",
                "design doc",
                "spec",
                "review",
            ],
        ),
        TopicRule(
            slug="finance-bills",
            keywords=[
                "invoice",
                "payment",
                "billing",
                "overdue",
                "tax",
                "statement",
                "quote",
                "estimate",
                "contract",
                "mortgage",
            ],
        ),
    ]


class ScannerConfig(BaseModel):
    poll_interval_seconds: int = Field(default=900, ge=60, le=86400)
    max_dispatches_per_cycle: int = Field(default=3, ge=0, le=20)
    max_dispatches_per_day: int = Field(default=15, ge=0, le=100)
    quiet_hours_start: int | None = Field(default=23, ge=0, le=23)
    quiet_hours_end: int | None = Field(default=7, ge=0, le=23)
    project_id: str | None = None
    dispatch_model: str = "pro"
    dispatch_tags: list[str] = Field(default_factory=lambda: ["proactive", "assistant"])
    continue_existing_thread: bool = True
    assign_topic_group: bool = True
    auto_resolve_external_replies: bool = True
    auto_archive_resolved_conversations: bool = True
    auto_archive_resolved_background_runs: bool = True
    default_topic: str = "general"
    topics: list[TopicRule] = Field(default_factory=default_topic_rules)

    def allowed_topic_slugs(self) -> list[str]:
        slugs = [t.slug for t in self.topics if t.slug]
        if self.default_topic and self.default_topic not in slugs:
            slugs.append(self.default_topic)
        return slugs


class ClassifierConfig(BaseModel):
    enabled: bool = True
    backend: str = "gemini_api"  # "gemini_api" (GEMINI_API_KEY) | "vertex" (Google Cloud ADC)
    vertex_project: str = ""
    vertex_location: str = "global"
    model: str = "gemini-4-argon"
    fallback_models: list[str] = Field(default_factory=lambda: ["gemini-4-neon"])
    batch_size: int = Field(default=12, ge=1, le=30)
    timeout_seconds: int = Field(default=60, ge=10, le=180)
    min_dispatch_priority: str = "medium"  # "high" | "medium" | "low"
    fail_open_on_error: bool = False


class EmailAccountConfig(BaseModel):
    name: str
    email: str
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    password_env: str
    query: str = "in:inbox newer_than:2d -category:promotions -category:social -category:forums"
    enabled: bool = True


class EmailConfig(BaseModel):
    enabled: bool = True
    lookback_hours: int = Field(default=48, ge=1, le=336)
    max_threads_per_account: int = Field(default=25, ge=1, le=100)
    draft_account: str = ""
    deduplicate_across_accounts: bool = True
    skip_if_draft_exists: bool = True
    scan_waiting_sent: bool = True
    waiting_min_days: int = Field(default=3, ge=1, le=30)
    waiting_max_days: int = Field(default=14, ge=2, le=60)
    max_waiting_threads_per_account: int = Field(default=15, ge=1, le=50)
    extract_pdf_attachments: bool = True
    max_pdf_attachment_bytes: int = Field(default=10_000_000, ge=100_000, le=25_000_000)
    max_pdfs_per_message: int = Field(default=2, ge=1, le=5)
    # Cross-check invoices against outgoing Interac e-Transfer / bank / PayPal confirmations
    reconcile_invoice_payments: bool = True
    payment_lookback_days: int = Field(default=60, ge=7, le=365)
    ignored_senders: list[str] = Field(
        default_factory=lambda: [
            "noreply@",
            "no-reply@",
            "donotreply@",
            "notifications@",
            "mailer-daemon@",
            "calendar-notification@google.com",
        ]
    )
    ignored_domains: list[str] = Field(
        default_factory=lambda: ["linkedin.com", "facebookmail.com", "marketing."]
    )
    ignore_subject_patterns: list[str] = Field(default_factory=list)
    ignore_sender_patterns: list[str] = Field(default_factory=list)
    accounts: list[EmailAccountConfig] = Field(default_factory=list)


class DriveWatcherConfig(BaseModel):
    enabled: bool = True
    lookback_hours: int = Field(default=48, ge=1, le=336)
    max_files: int = Field(default=25, ge=1, le=100)
    scan_comments: bool = True
    scan_shared_with_me: bool = True
    scan_meeting_notes: bool = True
    meeting_notes_patterns: list[str] = Field(
        default_factory=lambda: [
            "notes by gemini",
            "meeting notes",
            "meeting transcript",
            " - notes",
            "transcript",
        ]
    )
    drop_folder_ids: list[str] = Field(default_factory=list)
    drop_folder_names: list[str] = Field(default_factory=lambda: ["Proactive Inbox"])
    max_pdf_bytes: int = Field(default=15_000_000, ge=100_000, le=50_000_000)
    ignored_folder_ids: list[str] = Field(default_factory=list)


class CalendarWatcherConfig(BaseModel):
    enabled: bool = True
    calendar_id: str = "primary"
    calendar_ids: list[str] = Field(default_factory=list)
    include_subscribed_calendars: bool = True
    ignored_calendar_suffixes: list[str] = Field(
        default_factory=lambda: [
            "#holiday@group.v.calendar.google.com",
            "#contacts@group.v.calendar.google.com",
            "#weeknum@group.v.calendar.google.com",
        ]
    )
    lookahead_hours: int = Field(default=36, ge=1, le=168)
    min_lead_minutes: int = Field(default=30, ge=0, le=1440)
    require_external_or_agenda: bool = True
    ignore_all_day: bool = True


class LocalDropConfig(BaseModel):
    enabled: bool = False
    watch_dirs: list[str] = Field(default_factory=lambda: ["~/Documents/Proactive-Inbox"])
    extensions: list[str] = Field(default_factory=lambda: [".pdf", ".txt", ".md"])
    lookback_hours: int = Field(default=48, ge=1, le=336)
    max_files: int = Field(default=15, ge=1, le=50)
    max_file_bytes: int = Field(default=15_000_000, ge=10_000, le=50_000_000)


class DeadlineConfig(BaseModel):
    enabled: bool = True
    nudge_hours: list[int] = Field(default_factory=lambda: [48, 24])


class FeedbackConfig(BaseModel):
    enabled: bool = True
    auto_mute_threshold: int = Field(default=3, ge=2, le=20)
    max_prompt_signals: int = Field(default=15, ge=0, le=40)


class GoogleWorkspaceConfig(BaseModel):
    enabled: bool = False
    account_email: str = ""
    client_secret_path: str = "~/.config/agy-proactive-assistant/client_secret.json"
    token_path: str = "~/.config/agy-proactive-assistant/google_token.json"
    drive: DriveWatcherConfig = Field(default_factory=DriveWatcherConfig)
    calendar: CalendarWatcherConfig = Field(default_factory=CalendarWatcherConfig)


class AppConfig(BaseModel):
    state_db_path: str = str(DEFAULT_DB_PATH)
    env_file: str = str(DEFAULT_ENV_PATH)
    persona_path: str = str(DEFAULT_PERSONA_PATH)
    contacts_path: str = str(DEFAULT_CONTACTS_PATH)
    timezone: str = "UTC"
    user_identity: UserIdentityConfig = Field(default_factory=UserIdentityConfig)
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    classifier: ClassifierConfig = Field(default_factory=ClassifierConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    google_workspace: GoogleWorkspaceConfig = Field(default_factory=GoogleWorkspaceConfig)
    local_drop: LocalDropConfig = Field(default_factory=LocalDropConfig)
    deadlines: DeadlineConfig = Field(default_factory=DeadlineConfig)
    feedback: FeedbackConfig = Field(default_factory=FeedbackConfig)

    def resolved_db_path(self) -> Path:
        override = os.environ.get("PROACTIVE_ASSISTANT_DB")
        if override:
            return expand_user_path(override)
        return expand_user_path(self.state_db_path)

    def resolved_env_path(self) -> Path:
        return expand_user_path(self.env_file)

    def resolved_client_secret_path(self) -> Path:
        return expand_user_path(self.google_workspace.client_secret_path)

    def resolved_token_path(self) -> Path:
        return expand_user_path(self.google_workspace.token_path)

    def resolved_persona_path(self) -> Path:
        return expand_user_path(self.persona_path)

    def resolved_contacts_path(self) -> Path:
        return expand_user_path(self.contacts_path)

    def default_draft_account(self) -> str:
        if self.email.draft_account:
            return self.email.draft_account
        for acc in self.email.accounts:
            if acc.enabled:
                return acc.email
        return ""


def ensure_secure_dir(path: Path) -> None:
    """Create directory with owner-only 0700 permissions."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def atomic_write_secret(path: Path, content: str) -> None:
    """Atomically write a config or secret file with owner-only 0600 permissions."""
    ensure_secure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def parse_env_file(path: Path) -> dict[str, str]:
    """Read key=value pairs from a dotenv file without mutating os.environ."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def upsert_env_secret(path: Path, key: str, value: str) -> None:
    """Update or insert a single secret key in a 0600 .env file."""
    existing = parse_env_file(path)
    existing[key] = value
    lines = [f"{k}={v}" for k, v in sorted(existing.items())]
    atomic_write_secret(path, "\n".join(lines) + "\n")


def resolve_secret_env(env_var: str, cfg: AppConfig) -> str | None:
    """Resolve secret from process environment first, then standalone .env file."""
    val = os.environ.get(env_var)
    if val:
        return val
    env_map = parse_env_file(cfg.resolved_env_path())
    return env_map.get(env_var)


def load_config(path: str | Path | None = None) -> tuple[AppConfig, Path]:
    """Load AppConfig from explicit path, env override, or default location."""
    if path is None:
        env_path = os.environ.get("PROACTIVE_ASSISTANT_CONFIG")
        cfg_path = expand_user_path(env_path) if env_path else DEFAULT_CONFIG_PATH
    else:
        cfg_path = expand_user_path(path)

    if not cfg_path.exists():
        return AppConfig(), cfg_path

    raw: dict[str, Any] = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(raw), cfg_path


def save_config(cfg: AppConfig, path: Path) -> None:
    """Persist AppConfig atomically as YAML with 0600 permissions."""
    rendered = yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    atomic_write_secret(path, rendered)
