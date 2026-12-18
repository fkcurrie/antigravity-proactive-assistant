---
name: proactive-voice
description: >-
  Calibrate or refine the Proactive Assistant's writing voice (persona.md) and
  relationship memory (contacts.yaml) by sampling recent Sent emails read-only.
  Use when the user runs /proactive-voice or wants staged drafts to sound more
  like them or remember contact preferences (preferred names, default CCs, tone).
---

# Proactive Voice & Contacts Calibrator (`/proactive-voice`)

Help the user calibrate or refine `~/.config/agy-proactive-assistant/persona.md` and `~/.config/agy-proactive-assistant/contacts.yaml` so every staged draft genuinely matches their natural voice and contact preferences.

## Steps
1. Check whether `~/.config/agy-proactive-assistant/persona.md` and `~/.config/agy-proactive-assistant/contacts.yaml` already exist (read them if present).
2. To run or refresh calibration from real `[Gmail]/Sent` messages (read-only, ~36 diverse recent emails):
   ```bash
   CLI="$HOME/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh"
   "$CLI" calibrate-voice --samples 36
   ```
   *(Never copy passwords, account numbers, or sensitive secrets into `persona.md`.)*
3. Present the generated `persona.md` and `contacts.yaml` clearly in chat, highlighting:
   - Observed greetings, sign-offs, cadence, and phrases to avoid.
   - Key contacts with `preferred_name`, `tone`, `default_cc`, and `standing_rules`.
4. Invite the user to tweak anything directly in chat (e.g. *"Always CC my partner on property emails"*, *"Keep vendor replies shorter"*) and persist edits cleanly with `0600` permissions.
