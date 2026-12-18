---
name: proactive-audit
description: >-
  Run, resume, or review multi-year email archaeology audits for unresolved
  obligations (financial, tax, insurance, warranty, property, legal, refunds)
  or dropped relationships, and cherry-pick specific threads to research and draft.
  Use when the user runs /proactive-audit or asks to check old unanswered emails.
---

# Multi-Year Email Obligations Audit (`/proactive-audit`)

Guide the user through running, reviewing, or cherry-picking items from a resumable multi-year Gmail audit without ever flooding Gmail Drafts or the Antigravity sidebar.

## Steps
1. **Check existing reports first**: Look under `~/.local/share/agy-proactive-assistant/reports/` for an existing audit report before starting a fresh sweep.
2. **To run or resume an audit** (resumes automatically from SQLite checkpoints if interrupted):
   ```bash
   CLI="$HOME/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh"
   "$CLI" audit-history --years 5 --focus obligations --batch-size 10
   ```
   *(Supports `--focus obligations|relationships|all` and `--years 1..10`; automatically reconciles flagged invoices against outgoing Interac e-Transfer, PayPal, Wise, Zelle, Venmo, Square/Stripe, and bank transfer confirmations. To re-run payment reconciliation cleanly on an already-completed audit without re-calling Gemini, run `"$CLI" audit-reconcile --years 5 --focus obligations`.)*
3. **Present top findings cleanly**: Group High-priority items into **You Owe a Reply** and **Waiting on Them**, showing `#AuditID`, date, counterparty, clickable Gmail link, and 1-line summary.
4. **Cherry-pick drafting on request**: When the user selects specific `#AuditID` numbers:
   - Either run `"$CLI" audit-draft <ID>` to open a topic-grouped Antigravity chat, OR
   - Investigate right here via `get_email_thread` + `search_mail` (confirming it wasn't already resolved on another thread) and, if a reply is genuinely still needed, stage a threaded draft via `stage_gmail_draft` and display the complete draft (`To`, `Cc`, `Subject`, full body) for approval.
