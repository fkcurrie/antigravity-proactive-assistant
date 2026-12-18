---
name: proactive-setup
description: >-
  Interactive setup wizard for the Proactive Assistant plugin. Use when a user
  first installs the plugin or asks to configure Gmail IMAP accounts, Google
  Drive/Docs/Calendar read-only OAuth, the optional Gemini 4 pre-classifier,
  backlog seeding, or the background sidecar scanner.
---

# Proactive Assistant Guided Setup (`/proactive-setup`)

Walk the user step-by-step through configuring the standalone Proactive Assistant plugin cleanly and safely. Never ask the user to paste passwords or API keys directly into chat — direct them to run the interactive CLI commands in their terminal so secrets stay in `0600` local files (`~/.config/agy-proactive-assistant/.env`).

## Setup Steps

1. **Locate the bundled CLI wrapper**:
   - The installed plugin ships a self-bootstrapping CLI at `~/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh` (which automatically creates an isolated Python virtual environment in `~/.local/share/agy-proactive-assistant/venv` on first launch).
   - For convenience, suggest aliasing or symlinking `~/.local/bin/proactive-assistant` to that wrapper, or invoking it directly as `CLI=~/.gemini/config/plugins/proactive-assistant/scripts/run_cli.sh`.

2. **Initialise config & add Gmail account(s)**:
   ```bash
   "$CLI" init
   "$CLI" add-account --email you@example.com --name primary --user-name "Your Name" --timezone "America/New_York" --draft-account
   ```
   *(Users with multiple Gmail/Google Workspace accounts can run `add-account` once per account; forwarded copies are deduplicated automatically by `Message-ID`.)*

3. **Store Gmail App Password(s)** (requires 2-Step Verification at https://myaccount.google.com/apppasswords):
   ```bash
   "$CLI" set-imap-password --account you@example.com
   ```
   This saves the secret into `~/.config/agy-proactive-assistant/.env` (`0600`) and immediately tests a read-only IPv4 IMAP login.

4. **Configure Stage 2 Pre-Classifier (Optional but Recommended)**:
   - **Option A — Gemini API (`gemini_api`, default)**: Store an API key from Google AI Studio:
     ```bash
     "$CLI" set-api-key
     ```
   - **Option B — Vertex AI (`vertex`)**: Edit `~/.config/agy-proactive-assistant/config.yaml` and set `classifier.backend: "vertex"` and `classifier.vertex_project: "<your-gcp-project>"`.
   - **Option C — Deterministic filters only**: Set `classifier.enabled: false` in `config.yaml` (no API key required).

5. **Connect Google Drive, Docs, Sheets & Calendar (Optional, Read-Only)**:
   - Download a Desktop OAuth 2.0 Client JSON from Google Cloud Console (enable the Drive, Docs, Sheets, and Calendar APIs).
   - Run locally with a browser:
     ```bash
     "$CLI" auth-google --account you@example.com --client-secret /path/to/client_secret.json --copy-client-secret
     ```
   - Or over SSH / headless environments:
     ```bash
     "$CLI" auth-google --account you@example.com --client-secret /path/to/client_secret.json --copy-client-secret --print-url
     # Open URL, approve, copy full http://127.0.0.1:8766/?code=... redirect URL:
     "$CLI" auth-google --complete-url "<redirect_url>"
     ```

6. **Verify, Preview, Seed & Activate**:
   ```bash
   "$CLI" doctor
   "$CLI" scan --dry-run
   "$CLI" scan --seed        # Mark existing 48h backlog seen so old items don't flood you
   ```
   - Optionally test a single tracked item end-to-end with `"$CLI" queue` and `"$CLI" dispatch-one <id> --force`.
   - Finally, enable the **`Proactive Scanner`** sidecar (`proactive-assistant/proactive-scanner`) in Antigravity App (or set `"enabled": true` under `"sidecars"` in `~/.gemini/config/config.json`).

7. **Optional Companion Plugins**:
   - Recommend installing Google's official Workspace plugins (`agy plugin install gmail gdrive gdocs gsheets gslides gcalendar`) so once a background draft or brief is ready, the user can review and interactively send or edit directly from the same conversation.
