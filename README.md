# Proactive Assistant — Antigravity Plugin

A local-first **Google Antigravity** plugin, background sidecar scanner, and strictly read-and-draft MCP server that monitors your **Gmail** (INBOX + stale "waiting-on-reply" sent threads), **Google Drive / Docs / Sheets / PDFs** (including meeting notes, OCR fallback, and a `Proactive Inbox` drop folder), **Google Calendar** (primary + shared/subscribed calendars), and optional **local drop folders** in the background, performs bounded deep research, and prepares **threaded Gmail reply drafts** and **prep briefs** inside topic-grouped Antigravity conversations — **never sending email or mutating external files automatically**.

```mermaid
flowchart LR
    G["Gmail IMAP (Multi-Account)<br/>INBOX + Waiting-on-Reply Sent"] --> S["Proactive Scanner Sidecar<br/>(SQLite WAL + Rate Limits)"]
    D["Google Drive / Docs / PDFs<br/>Comments, Meeting Notes & Drop Folder"] --> S
    C["Google Calendar (Multi-Calendar)<br/>Primary + Subscribed Prep Window"] --> S
    L["Local Drop Folder (Opt-In)<br/>PDFs / Scanned Docs (OCR)"] --> S
    S --> F1["Stage 1: Deterministic Filters<br/>(Draft Guard, Noise, OTP, Quiet Hours)"]
    F1 --> F2["Stage 2: Zero-Tool Gemini 4<br/>Structured-JSON Pre-Classifier"]
    F2 -->|"Actionable only"| AGY["Topic-Grouped Antigravity Conversation<br/>(proactive-assistant_hub MCP + search_web)"]
    AGY --> DR["Staged Threaded Gmail Draft<br/>+ Research / Prep Briefing"]
    H["PreToolUse Safety Hook<br/>(safety_guard.py)"] -.->|"Hard-blocks sends/deletes/shares"| AGY
```

## Why This Exists

Official Google Workspace plugins (`gmail`, `gdrive`, `gdocs`, `gsheets`, `gcalendar`) are great interactive tools when you ask in chat, and built-in `/automation` cron jobs wake an LLM on every tick even when nothing changed. **Proactive Assistant** bridges the gap:

- **Exception-driven background scanning**: A lightweight local Python sidecar polls on a schedule (default 15 min), fingerprints threads/files/events in SQLite, and only wakes an Antigravity agent when something genuinely new and actionable arrives.
- **Two-stage noise elimination**:
  1. **Deterministic Stage 1**: Skips self-replied threads, threads where you already started a draft (`[Gmail]/Drafts` collision guard), `List-Unsubscribe`/auto-submitted mail, OTPs, configurable subject/sender regexes, self-only Drive edits, and all-day/declined/solo Calendar blocks.
  2. **Zero-Tool Gemini 4 Stage 2** (optional): Structured-JSON batch triage (`gemini-4-argon` with `gemini-4-neon` fallback, wrapped in per-run random-nonce XML delimiters) filters out routine FYIs, acknowledgements, and cold outreach before spawning a full conversation.
- **Chief-of-Staff soul, authentic voice & low-friction UX**:
  - **Sent-mail voice calibration (`/proactive-voice`)**: Samples ~36 diverse recent `[Gmail]/Sent` emails (strictly read-only) into editable `~/.config/agy-proactive-assistant/persona.md` and `~/.config/agy-proactive-assistant/contacts.yaml` (preferred names, tone tiers, default CCs, standing rules) so staged drafts sound genuinely like you.
  - **Clean sidebar titles & Executive Decision Cards**: Stage 2 generates crisp 4–7 word sidebar titles (replacing raw `Re:` subjects) and formats every chat as a scannable Decision Card with 1-word steering cues (`send`, `shorter`/`warmer`/`firmer`, `snooze 3d`, `dismiss`).
  - **Quiet restraint & real snooze**: Background runs that discover an item is already resolved automatically archive themselves so every unarchived chat genuinely needs your eyes; `snooze` archives now and resurfaces the same thread when the timer expires.
  - **Interactive slash commands**: `/proactive-inbox` (10-second triage board including open/partial invoices), `/proactive-invoices` (persistent Open Invoices Ledger & reconciliation), `/proactive-voice` (voice & contacts calibrator), `/proactive-audit` (multi-year obligations audit in chat), and `/proactive-setup` (guided setup).
- **Intelligent self-maintenance & deep email workflows**:
  - **Email PDF attachment OCR**: Automatically extracts text (with `tesseract` OCR fallback) from incoming PDF attachments (invoices, quotes, contracts, permits) for both Stage 2 pre-classification and `get_email_thread`.
  - **External-reply auto-resolution**: Detects when you reply to a tracked thread from your phone or Gmail web, marks the SQLite item and linked deadlines `done`, records positive sender feedback, and auto-archives the Antigravity sidebar chat (never deleting Gmail drafts).
  - **Commitment & deadline tracker**: Extracts hard due dates/expiries into SQLite and appends concise 48h and 24h reminders into the existing thread conversation — staying strictly read-only on Google Calendar.
  - **Self-tuning feedback loop**: Feeds recent dismiss/acted-on sender signals into Stage 2 Gemini 4 immediately, and reversibly mutes a sender in Stage 1 after 3+ consecutive dismissals with zero replies (`proactive-assistant feedback`).
  - **Open Invoices Ledger & 1-to-1 Multi-Rail Reconciliation (`/proactive-invoices`, `invoices-audit`, `invoice-mark-paid`)**: Extracts exact invoice numbers, per-invoice totals (handling wide-column progress-billing PDFs and carried-forward balances), due dates, and payment instructions from incoming emails and attached PDFs; reconciles **1-to-1** across outgoing transfers (**Interac e-Transfer**, **PayPal**, **Wise**, **Zelle**, **Venmo**, bank wires), **vendor receipts** (**QuickBooks**, **Square**, **Stripe**, *"Paid Invoice"*), and **cross-thread Sent proofs** — supporting 2–4 split-day transfers, combined multi-invoice payments, partial payment tracking (exact paid vs. remaining), offline bank-bill-pay bucketing, persistent manual `paid` overrides, and crisp `[INVOICE UNPAID]` Decision Cards (skipping unnecessary acknowledgement drafts) that auto-archive when payment lands.
  - **Resumable multi-year obligations audit** (`proactive-assistant audit-history --years 5 --focus obligations`): Sweeps `[Gmail]/All Mail` across accounts for both *You Owe a Reply* and *Waiting on Them*, cross-checked against 5 years of `Sent` headers and outgoing payment confirmations (`audit-reconcile`), writing a single ranked Markdown report so you can cherry-pick specific items to draft (`audit-draft <id>`) with zero sidebar flood.
- **Four zero-extra-account proactive workflows**:
  - **Stale "Waiting-on-Reply" follow-ups**: Scans sent threads (default 3–14 days old) where the counterparty hasn't replied, skips Calendar RSVPs and polite closings via Stage 1 + Stage 2 Gemini 4, and stages concise nudge drafts.
  - **Post-meeting notes & action extraction**: Automatically detects Google Meet / Gemini notes Docs in Drive (even when self-owned) and extracts decisions, action items, owners, and follow-up drafts.
  - **Multi-calendar discovery**: Auto-discovers visible subscribed/shared Google Calendars (filtering out holidays, birthdays/contacts, and week numbers).
  - **Native PDF + scanned OCR & Drop Folders**: Reads PDFs inside `get_drive_file_content` via `pdftotext`/`pypdf` with automatic `tesseract` OCR fallback for scanned documents, watches a Drive **`Proactive Inbox`** folder, and supports an opt-in local drop folder (`~/Documents/Proactive-Inbox`).
- **Topic-grouped & thread-continuous sidebar**:
  - Conversations are automatically sorted into collapsible Antigravity sidebar topic groups (`conversationGroupId`: `work-projects`, `finance-bills`, `home-personal`, `meetings-prep`, `general` — fully customisable via `scanner.topics` in `config.yaml`).
  - **One living conversation per email thread or Drive document**: when a follow-up reply or new comment arrives on a tracked thread, the scanner continues the existing unarchived conversation via `agentapi send-message` instead of creating duplicate chats.
- **Bounded deep research**: Each dispatched conversation correlates related emails, Drive docs, and web search within a crisp ~8–12 tool-call budget and lands cleanly in its own Antigravity project with tags (`proactive`, `assistant`, source, `topic:<slug>`, priority).
- **Defence-in-depth safety**:
  - **By construction**: The bundled `proactive-assistant_hub` MCP server exposes **11 read/draft/queue tools and zero send, delete, share, or calendar-write tools**.
  - **Least-privilege sidecar grants**: `sidecars/proactive-scanner/sidecar.json` grants access strictly to those 11 MCP tools — zero unattended shell execution.
  - **Lifecycle hook (`hooks.json`)**: `PreToolUse` (`scripts/safety_guard.py`) hard-denies outbound email sends (`gmail mutate send*`, `smtplib`) and destructive/sharing Workspace CLI commands during unattended runs, and enforces explicit confirmation (`force_ask`) interactively.
  - **Prompt-injection fencing**: Untrusted external payloads are always wrapped in cryptographic random-nonce XML tags (`<untrusted_source_data_*>`).

## Platform Support

| Surface | Support |
| --- | --- |
| **Antigravity App (Desktop — Linux / macOS)** | Full support: background Sidecar + MCP server + Skills + Rules + Hooks |
| **Antigravity CLI (`agy`)** | Full interactive support: MCP server + Skills + Rules + Hooks + CLI scanner (`scan`, `queue`, `doctor`) |
| **Remote Agents (Cloud)** | Not supported (uses a local `stdio` MCP server and local desktop Sidecar) |

Requires **Python 3.11+** (or `uv`). The bundled launcher (`scripts/bootstrap_venv.sh`) automatically creates an isolated virtual environment under `~/.local/share/agy-proactive-assistant/venv` on first run — no manual `pip install` needed.

---

## Installation

### 1. Install the plugin from GitHub

```bash
agy plugin install https://github.com/fkcurrie/antigravity-proactive-assistant
```

*(Optional but recommended)* Install Google's official Workspace plugins so you can interactively send approved drafts or edit Docs/Sheets/Slides from the same conversation:

```bash
agy plugin install gmail gdrive gdocs gsheets gslides gcalendar
```

### 2. Run Guided Setup (`/proactive-setup` or CLI)

In Antigravity chat, run `/proactive-setup`, or configure directly in your terminal:

```bash
CLI="$HOME/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh"

# 1. Initialise ~/.config/agy-proactive-assistant/config.yaml (0600) & SQLite WAL DB
"$CLI" init

# 2. Add one or more Gmail / Google Workspace accounts
"$CLI" add-account \
  --email you@example.com \
  --name primary \
  --user-name "Your Name" \
  --timezone "America/New_York" \
  --draft-account

# 3. Store Google App Password (from https://myaccount.google.com/apppasswords)
"$CLI" set-imap-password --account you@example.com

# 4. (Optional) Store GEMINI_API_KEY for the Stage 2 Gemini 4 pre-classifier
#    (Or configure Vertex AI / set classifier.enabled: false in config.yaml)
"$CLI" set-api-key

# 5. (Optional) Authorise read-only Google Drive, Docs, Sheets & Calendar OAuth
"$CLI" auth-google \
  --account you@example.com \
  --client-secret /path/to/client_secret.json \
  --copy-client-secret
```

> **Headless / SSH OAuth**: Pass `--print-url` to generate a PKCE consent URL you can open on any device, then complete with `--complete-url "<redirect_url>"`.

### 3. Verify, Calibrate & Enable the Sidecar

```bash
# Check every configured connection (read-only)
"$CLI" doctor

# Preview what would be dispatched without touching SQLite or opening conversations
"$CLI" scan --dry-run

# Mark existing 48-hour backlog as seen so only newly arriving items open conversations
"$CLI" scan --seed
```

To test a single item end-to-end before turning on continuous scanning:

```bash
"$CLI" queue
"$CLI" dispatch-one <item_id> --force
```

Finally, enable the **Proactive Scanner** sidecar in **Antigravity App** (or set `"enabled": true` under `"sidecars"."proactive-assistant/proactive-scanner"` in `~/.gemini/config/config.json`).

---

## Configuration Reference

User configuration lives at `~/.config/agy-proactive-assistant/config.yaml` (`0600`, reloaded automatically every scan cycle) and secrets at `~/.config/agy-proactive-assistant/.env` (`0600`). See [config.example.yaml](config.example.yaml) for every option, including:

- `scanner.poll_interval_seconds` (default `900` = 15 min)
- `scanner.max_dispatches_per_cycle` (default `3`) & `max_dispatches_per_day` (default `15`)
- `scanner.quiet_hours_start` / `quiet_hours_end` (default `23`–`7` local time)
- `persona_path` (`~/.config/agy-proactive-assistant/persona.md`) & `contacts_path` (`~/.config/agy-proactive-assistant/contacts.yaml`) — editable voice & relationship profiles generated via `calibrate-voice` / `/proactive-voice`
- `scanner.continue_existing_thread` (default `true`), `scanner.assign_topic_group` (default `true`), `scanner.auto_resolve_external_replies` (default `true`), `scanner.auto_archive_resolved_conversations` (default `true`), & `scanner.auto_archive_resolved_background_runs` (default `true`)
- `scanner.topics` (custom topic slugs with keyword, sender-domain, or source rules; also passed to the Gemini 4 pre-classifier)
- `email.extract_pdf_attachments` (default `true`, `max_pdf_attachment_bytes: 10000000`, `max_pdfs_per_message: 2`)
- `email.reconcile_invoice_payments` (default `true`, `payment_lookback_days: 60`) — cross-checks invoices against outgoing Interac e-Transfer, PayPal, Wise, Zelle, Venmo, Square/Stripe, and bank transfer confirmations
- `deadlines.enabled` (default `true`, `nudge_hours: [48, 24]`) & `feedback.enabled` (default `true`, `auto_mute_threshold: 3`)
- `email.skip_if_draft_exists` (default `true`), `email.deduplicate_across_accounts` (default `true`), & `email.scan_waiting_sent` (default `true`, `waiting_min_days: 3`, `waiting_max_days: 14`)
- `email.ignore_subject_patterns` & `email.ignore_sender_patterns` (custom regex ignore lists)
- `google_workspace.drive.scan_meeting_notes` (default `true`) & `drop_folder_names` (default `["Proactive Inbox"]`)
- `google_workspace.calendar.include_subscribed_calendars` (default `true`) & `calendar_ids`
- `local_drop.enabled` (default `false` — opt-in local folder watcher for `~/Documents/Proactive-Inbox`, supports PDF + optional `pdftotext`/`pdftoppm`/`tesseract` OCR)
- `classifier.backend`: `"gemini_api"` (default), `"vertex"`, or `classifier.enabled: false`

## Development & Testing

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
.venv/bin/ruff check src tests scripts
agy plugin validate --strict .
```

## Licence

Licensed under the [Apache License 2.0](LICENSE).
