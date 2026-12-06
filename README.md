# pMail-Vault

pMail-Vault is a local-first email triage system built as an Obsidian vault and a Python CLI (`pmail`). It pulls personal email threads and BuildTrack reference records into plain markdown, lets an agent draft reviewable triage proposals, and executes only the actions a human approves.

## How it works

Every vault stamped from `template/` follows a three-stage ICM pipeline over typed markdown shelves:

1. **Ingest (`01_ingest`)** — `pmail sync` fetches email threads into `mail/` with `status: new` and applies deterministic rules from `_shared/mail-rules.md`. `pmail sync-bt` mirrors BuildTrack jobs, projects, and contacts into `_ref/buildtrack/`, and `_tools/index.py` rebuilds the folder indexes.
2. **Triage (`02_triage`)** — An agent reads `pmail queue`, treats email text strictly as untrusted data, classifies each thread, writes a one-line `summary` plus checked `> [!important] Agent Proposal` lines, and sets `status: review`.
3. **Apply (`03_apply`)** — A human reviews the queue in Obsidian, edits or unchecks proposals, and flips `status:` to `approve` (or `mute`). `pmail apply` executes approved actions against BuildTrack and linked vault notes, records each action in `.local/state.sqlite` for idempotency, and flips `status:` to `triaged` or `muted`.

## Stamping a vault with `pmail init`

Run `pmail init <vault-path>` to create a working vault from `template/`:

```bash
pmail init ~/Dropbox/pMail-Vault
```

`pmail init` copies the `template/` scaffold into the target folder, initializes `.local/config.toml` and `.local/state.sqlite`, and marks `.local/` ignored by Dropbox. Follow `setup/questionnaire.md` inside the new vault to configure your mail provider (`gmail` or `imap`), mailbox address, and BuildTrack CLI path.

## Obsidian Bases setup

1. Open the initialized vault folder in Obsidian (1.9 or newer).
2. Enable the built-in **Bases** core plugin in **Settings → Core plugins**.
3. Open `01_Triage.base` to use the five built-in views:
   - **Queue** — threads in `review` or `new`, grouped by `bucket` and sorted newest first.
   - **Waiting On** — threads waiting on `us` or `party`.
   - **All Mail** — every synced thread in `mail/`.
   - **Muted** — threads silenced by manual mute or `_shared/mail-rules.md`.
   - **For This Note** — embedded inside project notes (`![[01_Triage.base#For This Note]]`) to show threads linked to that note.
4. Optional: install the **Kanban** community plugin to use `02_Board.md` (`Decision`, `Waiting on Us`, `Waiting on Party`, `Done`).

## 5-minute cron loop

Run the sync and apply cycle every five minutes so incoming threads appear in Obsidian and human-approved actions execute without manual commands:

```cron
*/5 * * * * cd /path/to/vault && pmail sync && pmail sync-bt && python3 -I _tools/index.py _ref/buildtrack/jobs _ref/buildtrack/projects _ref/buildtrack/contacts projects && pmail apply
```

Stage `02_triage` runs on the same cadence (or on demand whenever `pmail queue` returns `status: new` threads) using any agent that can read `stages/02_triage/CONTEXT.md`.

## Dropbox and `.local/` ignore behavior

Markdown notes (`mail/`, `projects/`, `_ref/buildtrack/`, `_shared/`, `01_Triage.base`, `02_Board.md`) live in the vault root and sync across machines through Dropbox. Machine-local secrets and runtime state live inside `.local/`:

- `.local/config.toml` — provider selection, mailbox settings, and CLI paths
- `.local/state.sqlite` — sync cursors and `applied_actions` idempotency log
- `.local/` OAuth tokens or IMAP credentials

`pmail init` applies Dropbox's ignore attribute (`com.dropbox.ignored` extended attribute on Linux/macOS) to `.local/` so credentials and SQLite lock/WAL files never leave the machine or cause sync conflicts. Verify the attribute whenever moving a vault to a new host.
