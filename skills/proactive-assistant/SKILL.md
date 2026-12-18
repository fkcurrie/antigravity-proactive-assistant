---
name: proactive-assistant
description: >-
  Review and execute proactive background action items discovered across Gmail
  (including stale waiting-on-reply sent threads), Google Drive/Docs/Sheets/PDFs
  (including meeting notes and Proactive Inbox drop folders), multi-calendar
  Google Calendar, and opt-in local drop folders. Use when investigating a
  dispatched proactive item, checking the pending queue, running deep research
  to craft a threaded Gmail reply or follow-up nudge draft, extracting
  post-meeting action items, analysing PDF quotes/invoices, or preparing
  upcoming meeting briefs.
---

# Proactive Assistant Workflow

You have access to the standalone read-and-draft MCP server (`proactive-assistant_hub`), designed to work both standalone and alongside Google's official Marketplace plugins (`gmail`, `gdrive`, `gdocs`, `gsheets`, `gslides`, `gcalendar`).

## Available MCP Tools (Read-Only & Draft-Only)

- **Queue & Telemetry**: `list_pending_items`, `get_item_details`, `update_item_status`, `get_scanner_status`
- **Gmail (Multi-Account IMAP)**: `search_mail`, `get_email_thread`, `stage_gmail_draft`
- **Google Drive / Docs / Sheets / PDFs**: `search_drive_files`, `get_drive_file_content` (natively extracts text from PDFs with automatic scanned OCR fallback), `list_drive_comments`
- **Google Calendar (Multi-Calendar)**: `list_upcoming_events`

## Research Budget (Keep Background Runs Crisp)

Aim to complete each background proactive item within **~8–12 tool calls (~60 seconds)** rather than exhaustively crawling historical archives:
- Fetch the target thread (`get_email_thread`) or Drive file (`get_drive_file_content` + `list_drive_comments`) first.
- Run at most **2–3 narrow `search_mail` / `search_drive_files` queries** (using `newer_than:60d` or specific sender/reference IDs, `limit=5`–`8`) and **2–3 targeted `search_web` queries** only when external facts materially strengthen the draft or brief.
- Once you have enough grounded facts to write a sharp, accurate draft or brief, stop researching immediately, call `stage_gmail_draft` (if replying) and `update_item_status`, and deliver your final response.

## Execution Playbook by Source

### 1. Actionable Email & Stale "Waiting-on-Reply" Follow-Ups (`source = email`)
1. **Gather full thread context**: Call `get_email_thread(thread_id_hex=..., account=...)` so you see the full conversation — including any automatically extracted PDF attachment text (`pdf_attachments_text`, with scanned OCR fallback).
   - If the item is a **waiting-on-reply follow-up** (`followup_mode` — the user's last sent message has gone unanswered for several days), first double-check via `search_mail` that the recipient did not reply on a separate thread or under a different subject.
   - If the item is a **48h/24h deadline nudge**, check read-only whether the user already replied or paid; if closed, mark `status="done"`, otherwise refresh the draft clearly highlighting the exact due date/amount.
2. **Correlate supporting sources**:
   - Use `search_mail` if earlier threads with the same contact, vendor, quote number, or reference ID exist.
   - Use `search_drive_files` / `get_drive_file_content` if the email references a shared doc, spreadsheet, PDF estimate, or presentation.
3. **Deep research**: Use `search_web` whenever technical specs, product comparisons, pricing benchmarks, policy rules, schedules, or options will make the response materially stronger. Cite verified facts concisely.
4. **Stage a threaded Gmail draft**:
   - Call `stage_gmail_draft(...)` with the exact parent `in_reply_to` (`Message-ID`), `references`, and `thread_id_hex` so Gmail threads the draft cleanly in the configured draft account.
   - For waiting-on-reply items, keep the follow-up nudge brief, warm, and easy to reply to — re-asking the specific open question concisely.
   - Check recipients carefully (for example, avoid replying-all to external regulators or unrelated CCs on internal strategy replies).
   - **Never send the email.**
5. **Update queue & present full review**:
   - Call `update_item_status(item_id=..., status="drafted", draft_ref=<gmail_url>, notes=<brief summary>)`.
   - Display in chat:
     - **Research & Context Summary** (bulleted findings, verified figures/dates, open questions for the user)
     - **Clickable Gmail Thread Link**
     - **Full Staged Draft** (`To`, `Cc` if present, `Subject`, and the entire body verbatim)

### 2. Google Drive / Docs / Sheets / PDFs & Meeting Notes (`source = drive`)
1. Call `get_drive_file_content(file_id=...)` (works for Google Docs, Sheets, Slides, text files, and PDFs including scanned OCR) and `list_drive_comments(file_id=...)` to inspect the live document and every unresolved comment.
2. Tailor your output to the document type:
   - **Meeting notes / transcripts** (`meeting_notes_action_extraction`): Extract key decisions, open questions, and concrete action items with owners/deadlines; stage a concise follow-up recap or task-confirmation Gmail draft if external attendees were involved.
   - **Drive drop-folder PDFs / invoices / quotes / contracts** (`drive_drop_folder_document`): Extract key amounts, dates, clauses, deadlines, and anomalies; cross-reference prior quotes or emails with `search_mail`, and stage a follow-up draft if a reply or clarification is needed.
   - **Shared document edits / comments**: Draft concrete proposed replies to each unresolved comment (and/or a suggested document edit summary).
3. **Do NOT post comments, alter permissions, or overwrite live shared documents** without explicit user approval.
4. Call `update_item_status(item_id=..., status="drafted", notes=...)` and present a crisp briefing with the Drive link and proposed responses.

### 3. Upcoming Calendar Meeting Prep (`source = calendar`)
1. Inspect the calendar name, event attendees, agenda, location, and attached Drive links.
2. Call `search_mail` for recent correspondence with external attendees and `get_drive_file_content` for any attached or related docs or PDFs.
3. Run targeted web research on agenda topics, participants, venues, or open decisions.
4. If sending a quick pre-meeting confirmation or agenda note would help, stage a draft via `stage_gmail_draft`.
5. Call `update_item_status(item_id=..., status="drafted", notes=...)` and present a concise **Meeting Prep Brief** (Goal, Recent Context, Key Facts/Numbers, Open Questions & Decisions, Links).

### 4. Local Drop-Folder Documents (`source = local_file`)
1. Call `get_item_details(item_id=...)` to read the pre-extracted document text (including scanned PDF OCR) stored in the item context without running shell commands.
2. Cross-reference related emails (`search_mail`) and Drive files (`search_drive_files`), plus targeted web research if useful.
3. Extract key terms, amounts, dates, obligations, and recommended next steps; if a vendor, broker, or contact follow-up email is warranted, stage a threaded draft via `stage_gmail_draft`.
4. Call `update_item_status(item_id=..., status="drafted", notes=...)` and present a clear briefing citing the local file path and any staged draft.

## Interactive Follow-Up
When the user reviews a proactive conversation and explicitly asks to **send** a draft, **post** a Drive comment, or **edit** a Doc/Sheet/Slide deck, use the official Google Workspace plugins (`gmail`, `gdocs`, `gsheets`, `gslides`, `gdrive`, `gcalendar`) after confirming the exact final text and recipients.
