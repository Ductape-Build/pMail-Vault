# 01_ingest - Pull new mail and BuildTrack references

One job: pull new email threads and BuildTrack reference records into the vault and rebuild folder indexes.

## Inputs
- Working (this run): `../../mail/`
- Working (this run): `../../_ref/buildtrack/`
- Reference (every run): `../../_shared/schema.md`
- Reference (every run): `../../_shared/mail-rules.md`
- Reference (every run): `../../_templates/mail-thread.md`

Do NOT load: email thread bodies inside `mail/`, other stages' contracts or outputs, or full BuildTrack reference notes.

## Process
1. Confirm machine-local configuration exists under `.local/config.toml` (created by `pmail init`). If missing, stop and complete `setup/questionnaire.md`.
2. Run `pmail sync` from the vault root to fetch new or updated threads into `mail/` with `status: new` (or `status: muted` when a deterministic rule in `_shared/mail-rules.md` matches).
3. Run `pmail sync-bt` from the vault root to refresh read-only BuildTrack mirrors under `_ref/buildtrack/jobs/`, `_ref/buildtrack/projects/`, and `_ref/buildtrack/contacts/`.
4. Run `python3 -I _tools/index.py _ref/buildtrack/jobs _ref/buildtrack/projects _ref/buildtrack/contacts projects` to rebuild every generated `_index.md`.
5. Record the run verdict in `stages/01_ingest/output/check.md`.

## Outputs
- New or updated thread notes -> `mail/`
- Refreshed BuildTrack reference notes -> `_ref/buildtrack/jobs/`, `_ref/buildtrack/projects/`, `_ref/buildtrack/contacts/`
- Generated indexes -> `_ref/buildtrack/jobs/_index.md`, `_ref/buildtrack/projects/_index.md`, `_ref/buildtrack/contacts/_index.md`, `projects/_index.md`
- Run verdict -> `stages/01_ingest/output/check.md`

## Check
The ingest runner writes `stages/01_ingest/output/check.md` with first line `pass` (followed by synced thread, BuildTrack record, and index counts) or `fail: <why>` if `pmail sync`, `pmail sync-bt`, or `_tools/index.py` fails. Stop the pipeline if line 1 is not `pass`.
