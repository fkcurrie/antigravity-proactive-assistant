---
name: proactive-inbox
description: >-
  Instant Chief-of-Staff triage dashboard across all pending proactive drafts,
  approaching deadlines, waiting-on-reply items, and snoozed threads. Use when
  the user runs /proactive-inbox or asks for a quick overview of what needs
  their attention right now.
---

# Proactive Inbox Triage (`/proactive-inbox`)

Present a crisp, 10-second Chief-of-Staff overview of everything currently needing the user's attention across Gmail, Drive, Calendar, local drop folders, and tracked deadlines — using only `proactive-assistant_hub` MCP tools.

## Steps
1. Call `get_scanner_status(recent_runs_limit=3)` to fetch open deadlines, `open_invoices`, snoozed items, muted senders, and scanner health.
2. Call `list_pending_items(status="drafted", limit=20)`, `list_pending_items(status="dispatched", limit=20)`, and `list_pending_items(status="new", limit=10)`.
3. Present a clean numbered **Chief-of-Staff Triage Board** (skip empty sections):
   - **1. Drafts Ready to Approve (`drafted`)** — `#id`, topic, title, 1-line summary, clickable Gmail link.
   - **2. Open & Partial Invoices (`open_invoices`)** — Ledger `#id`, vendor & invoice `#`, total due / remaining balance, due date, clickable Gmail link.
   - **3. Approaching Deadlines** — due date, topic, title, and what expires.
   - **4. Open / Waiting Items (`dispatched` / `new`)** — `#id`, topic, title, next step.
   - **5. Snoozed (Returning Later)** — `#id`, title, resurface date.
4. Close with one quick batch-steering line:
   > Reply with any `#ID` to open its full draft, or batch-act in one line (e.g. `paid #7`, `dismiss #12`, `snooze #15 3d`, `done #18`).
