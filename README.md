# Google Messages Festive Drip CLI (`gmessages-nye-drip`)

Personalized **Google Messages for Web** (`messages.google.com/web`) New Year's Eve & holiday drip sender for Linux. Imports Google Contacts (`.csv` or `.vcf`), filters out businesses/toll-free/shortcodes, opens a localhost web checklist curator, builds a jittered anti-spam ~1-hour schedule with unique first-name message variations, and delivers RCS/SMS messages through a persistent paired Chrome profile via Playwright.

## Carrier & Google Jibe RCS Anti-Spam Guardrails

Consumer phone numbers are aggressively monitored by mobile carriers and Google's Jibe RCS anti-spam filters. Sending identical copy-paste blasts at high speed (>50–80 identical texts/hr) can trigger temporary RCS suspension or carrier SMS filtering. `gmessages-nye-drip` builds in layered protections:

- **120+ unique natural festive variations** (`templates.default.json`, customizable in `~/.config/gmessages-nye-drip/templates.json`) with `{first_name}`, `{year}`, `close`/`general` tiers, and deterministic round-robin deck assignment so virtually every recipient receives a distinct message.
- **Randomized human-like jitter & pacing floor** (`--min-delay-sec 20`, `--max-per-hour 110`): shuffles recipient order (avoiding alphabetical lockstep), spreads deliveries naturally across `--window-minutes 60`, and warns/auto-extends if your enabled count exceeds safe hourly limits.
- **Double-text, crash-resume & draft protection (`v1.1.0`):**
  - Two-phase write-ahead atomic delivery ledger (`~/.config/gmessages-nye-drip/state-<year>.json` + `.bak` backup) records `in_flight` intent *before* clicking Send, preserves `uncertain_sent` if the phone disconnects right after the composer clears, refuses to reset corrupt ledgers, and holds an exclusive `flock` run lock (`.run-<year>.lock`) so overlapping runs or crash resumes NEVER double-text a contact.
  - Canonical E.164 phone deduplication across CSV imports, manual spreadsheet edits, review UI saves, ledger lookups, and schedule building.
  - DST-safe target-date local timezone resolution (`America/New_York` / OS local TZ rules evaluated at Jan 1, not the current date) and monotonic minimum inter-send delay enforcement.
  - Preserves existing unfinished drafts inside any contact's composer (`skipped_existing_draft`).
  - Inspects only **outgoing** recent messages in a thread (`skipped_already_greeted` across `"Happy New Year"`, `"Happy {year}"`, `"Cheers to {year}"`, and exact planned message snippets) so you never double-send if you manually texted someone at 12:01 AM — while still replying normally if *they* texted *you* `"Happy New Year!"` first.
  - Refuses to send if a stale `systemd` timer wakes up days late (`--abort-after`, default `start_at + 4 hours`), and wraps live runs with `systemd-inhibit --what=idle:sleep`.
- **Pre-Flight Readiness Validation (`--preflight` / `--validate`):** Non-destructive end-to-end audit checking timezone/DST offsets, `recipients.csv` duplicates & phone validity, template placeholders, ledger integrity & ambiguous entries, active run locks, pacing simulation, Chrome profile status, and `systemd` timer/service consistency (`--check-systemd`, `--json`, `--strict`).

## Quick Setup

```bash
git clone https://github.com/aol-/gmessages-nye-drip.git
cd gmessages-nye-drip
./install.sh
```

`install.sh` creates an isolated `.venv` with `playwright`, detects your system Google Chrome (or downloads Chromium if needed), initializes private `0700` user directories (`~/.config/gmessages-nye-drip` and `~/.local/share/gmessages-nye-drip`), and installs `~/.local/bin/gmessages-nye-drip`.

## Step-by-Step Workflow

### 1. Pair Google Messages for Web (One-Time)

```bash
gmessages-nye-drip pair
```

In the opened Chrome window, toggle **"Remember this computer"** ON and pair via QR code or Google Account sign-in. Once paired, verify anytime (especially on Dec 31 evening):

```bash
gmessages-nye-drip check-session
```

### 2. Export & Import Google Contacts

Export your contacts from [contacts.google.com](https://contacts.google.com) as **Google CSV** or **vCard (`.vcf`)**, then import:

```bash
gmessages-nye-drip import-contacts ~/Downloads/contacts.csv
# Or vCard / merge additional exports while preserving prior edits:
gmessages-nye-drip import-contacts ~/Downloads/contacts.vcf --prefer-nickname --merge
```

`import-contacts` picks the best mobile number per contact (skipping Fax/Pager), normalizes to E.164, deduplicates numbers, cleans honorifics/ALL-CAPS names, and auto-disables shortcodes, toll-free numbers, nameless entries, and service/business keywords into `~/.config/gmessages-nye-drip/recipients.csv`.

### 3. Curate Who Receives a Text

Launch the localhost-only (`127.0.0.1`) contact curator UI to search, toggle checkboxes, edit nicknames, mark `close` friends/family, add custom messages, and preview exact rendered texts:

```bash
gmessages-nye-drip review
```

You can also edit `~/.config/gmessages-nye-drip/recipients.csv` directly in any spreadsheet or text editor.

### 4. Pre-Flight Readiness Audit, Preview Plan & Self-Test

Run a non-destructive pre-flight readiness check (verifies timezone/DST offset, contact deduplication, template placeholders, ledger integrity, pacing rate, Chrome profile, and optional `systemd` timer consistency without opening Chrome or sending any SMS):

```bash
gmessages-nye-drip --preflight
# Or subcommand with JSON & systemd timer cross-check:
gmessages-nye-drip preflight --check-systemd --json
gmessages-nye-drip validate --strict
```

Preview the exact shuffled timestamps, pacing rate, and personalized messages without opening a browser:

```bash
gmessages-nye-drip plan --start-at "2027-01-01T00:05:00" --window-minutes 60
gmessages-nye-drip status --json
```

Test end-to-end delivery on **your own phone number** first:

```bash
# Rehearse UI navigation & typing without clicking Send:
gmessages-nye-drip test-send --to "+15550101002" --first-name "Test" --ui-dry-run

# Send one real test text to yourself:
gmessages-nye-drip test-send --to "+15550101002" --first-name "Test"
```

### 5. Arm the Midnight Schedule (Jan 1, 12:05 AM – 1:05 AM)

Option A — Install a `systemd --user` timer (keep your PC unlocked/logged in and your phone charged on Wi-Fi):

```bash
gmessages-nye-drip schedule-install --start-at "2027-01-01 00:05:00" --window-minutes 60
gmessages-nye-drip schedule-status
# Remove later:
gmessages-nye-drip schedule-remove
```

Option B — Start manually on New Year's Eve evening (pre-verifies Google Messages session immediately, blocks idle sleep via `systemd-inhibit`, and begins dripping at 12:05 AM):

```bash
gmessages-nye-drip run --wait-until "2027-01-01T00:05:00" --window-minutes 60
```

## Privacy & Security

All personal contact exports, `recipients.csv`, `state-<year>.json`, and Chrome pairing cookies stay strictly inside your private `0700` local XDG directories (`~/.config/gmessages-nye-drip` and `~/.local/share/gmessages-nye-drip`) and are git-ignored.

## License

GPL-3.0-or-later — [labs.yuup.com](https://labs.yuup.com)
