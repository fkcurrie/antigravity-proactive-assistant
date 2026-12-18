---
name: proactive-invoices
description: >-
  Review, refresh, or clear the persistent Open Invoices Ledger (unpaid bills,
  partial payments with remaining balance, offline bank-bill-pay bills, and
  1-to-1 reconciled Interac/QuickBooks/PayPal/Sent proofs). Use when the user
  runs /proactive-invoices or asks which invoices are paid or unpaid.
---

# Open Invoices Ledger (`/proactive-invoices`)

Give the user a crystal-clear, 1-to-1 reconciled view of open, partial, offline-rail, and verified-paid invoices across all configured Gmail accounts.

## Steps
1. **Inspect live ledger state immediately**:
   - Call `get_scanner_status(recent_runs_limit=3)` to read `open_invoices` and `invoices_by_status`.
   - For the full multi-year ledger or filtered view, run:
     ```bash
     CLI="$HOME/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh"
     "$CLI" invoices --status actionable --months 18
     ```
2. **Refresh PDF extraction & 1-to-1 payment reconciliation on demand** (when the user asks for a fresh check or new payments just landed):
   ```bash
   "$CLI" invoices-audit --years 5 --active-months 18
   ```
3. **Present a crisp Invoice Ledger Summary**:
   - **Active Open & Partial (Last 18 Months)**: Ledger `#ID`, date, vendor & invoice `#`, status (`UNPAID` / `PARTIAL`), total due, paid, remaining, due date / payment instructions, clickable Gmail link.
   - **Offline / Bank Bill-Pay to Verify**: Municipal tax notices, clinic bills, or auto service paid via online banking / tap without email receipts.
   - **Verified Paid (1-to-1 Matched)**: Show clickable proof links for any recently settled invoices the user asks about.
4. **Clearing bills permanently**:
   - Whenever the user confirms a bill was settled offline (e.g. `paid #12 via online banking`) or cancelled (`dismiss #15`), run:
     ```bash
     "$CLI" invoice-mark-paid <ID> --status paid --note "<note>"
     ```
   - Manual overrides persist permanently in SQLite across all future automated scans and audits.
