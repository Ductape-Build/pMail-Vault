# 03_apply - Execute approved actions and mute rules

One job: execute checked proposals on human-approved threads and persist deterministic mute rules for muted threads.

## Inputs
- Working (this run): `../../mail/`
- Reference (every run): `../../_shared/schema.md`
- Reference (every run): `../../_shared/triage-rules.md`
- Reference (every run): `../../_shared/mail-rules.md`

Do NOT load: `status: new` or `status: review` threads, raw email bodies, `stages/01_ingest/` outputs, or full `_ref/buildtrack/` notes.

## Process
1. Run `pmail apply` from the vault root.
2. For each `mail/` note with `status: approve`, `pmail apply` parses checked (`- [x]`) proposal lines under `> [!important] Agent Proposal`, executes each action (`log_note`, `create_task`, `update_waiting_on`, `flag_change_order`, `link_thread`) once, records it in `.local/state.sqlite` (`applied_actions`), and flips `status: triaged`.
3. For each `mail/` note with `status: mute`, `pmail apply` appends a deterministic mute row to `_shared/mail-rules.md` and flips `status: muted`.
4. Leave any thread with a failed action unchanged (not `triaged`) and report the error in `stages/03_apply/output/check.md`.

## Outputs
- Applied BuildTrack / vault updates and updated thread frontmatter (`status: triaged` or `status: muted`) -> `mail/`
- Appended mute rules (when threads were marked `mute`) -> `_shared/mail-rules.md`
- Execution ledger -> `.local/state.sqlite` (`applied_actions` table)
- Run verdict -> `stages/03_apply/output/check.md`

## Check
`pmail apply` writes `stages/03_apply/output/check.md` with first line `pass` (plus counts of executed actions, triaged threads, and added mute rules) or `fail: <why>`, and records every executed action in `.local/state.sqlite` (`applied_actions`) so retries remain idempotent.
