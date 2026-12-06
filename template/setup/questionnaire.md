# Setup Questionnaire

Complete this checklist once after running `pmail init` to stamp a new vault. Machine-local settings go in `.local/config.toml`; shared routing rules go in [_shared/mail-rules.md](../_shared/mail-rules.md).

## 1. Mail provider

- [ ] Choose provider: `gmail` (Google OAuth / `gws`) or `imap` (IMAP host, port, app password).
- [ ] Store credentials inside `.local/` only — never commit or sync them outside `.local/`.

## 2. Mailbox address and sync scope

- [ ] Set the primary mailbox address in `.local/config.toml`.
- [ ] Confirm initial lookback window and optional label/folder filter (e.g., `INBOX`) so `pmail sync` pulls only active mail.

## 3. BuildTrack CLI path

- [ ] Confirm the `buildtrack` CLI binary path (or PATH availability) in `.local/config.toml`.
- [ ] Run `pmail sync-bt` once and verify `_ref/buildtrack/jobs/`, `_ref/buildtrack/projects/`, and `_ref/buildtrack/contacts/` populate.

## 4. Dropbox ignore verification

- [ ] Verify `.local/` has Dropbox's ignore attribute set (`com.dropbox.ignored` extended attribute) so OAuth tokens, credentials, and `.local/state.sqlite` do not sync across machines.
- [ ] Confirm `01_Triage.base` opens cleanly in Obsidian (Bases core plugin enabled).

## 5. Cron cadence

- [ ] Install the 5-minute ingest + apply loop (adjust interval if needed):
  ```cron
  */5 * * * * cd /path/to/vault && pmail sync && pmail sync-bt && python3 -I _tools/index.py _ref/buildtrack/jobs _ref/buildtrack/projects _ref/buildtrack/contacts projects && pmail apply
  ```
- [ ] Decide whether stage `02_triage` runs on the same 5-minute cadence or on demand when `pmail queue` is non-empty.
