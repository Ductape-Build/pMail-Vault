# pMail-Vault - Pipeline and Record Library

Pull mail and BuildTrack references, draft human-reviewed proposals, and apply only approved actions.

## Pipeline

| Stage | Job | Check |
|---|---|---|
| [01_ingest](stages/01_ingest/CONTEXT.md) | Pull new mail and BuildTrack mirrors; rebuild `_index.md` files | Script writes `stages/01_ingest/output/check.md` |
| [02_triage](stages/02_triage/CONTEXT.md) | Classify `status: new` mail and write `Agent Proposal` checkboxes | Human reviews in [01_Triage.base](01_Triage.base) |
| [03_apply](stages/03_apply/CONTEXT.md) | Execute checked proposals on `approve` and persist rules on `mute` | `pmail apply` writes `stages/03_apply/output/check.md` |

## Record shelves

| Shelf | Shape | Naming | Index |
|---|---|---|---|
| `mail/` | One note per thread (`_templates/mail-thread.md`) | `kebab-case` | Queried via [01_Triage.base](01_Triage.base) |
| `projects/` | Coordination notes (`_templates/project.md`) | `Title Case` | [projects/_index.md](projects/_index.md) |
| `_ref/buildtrack/jobs/` | Read-only BuildTrack job mirrors | `Title Case` | [_ref/buildtrack/jobs/_index.md](_ref/buildtrack/jobs/_index.md) |
| `_ref/buildtrack/projects/` | Read-only BuildTrack project mirrors | `Title Case` | [_ref/buildtrack/projects/_index.md](_ref/buildtrack/projects/_index.md) |
| `_ref/buildtrack/contacts/` | Read-only BuildTrack contact mirrors | `Title Case` | [_ref/buildtrack/contacts/_index.md](_ref/buildtrack/contacts/_index.md) |

## Thread lifecycle

- Main path: `new` -> `review` -> `approve` -> `triaged`
- Mute path: `new` or `review` -> `mute` -> `muted` (or `new` -> `muted` directly via [_shared/mail-rules.md](_shared/mail-rules.md))

## Factory vs. product

- **Factory (stable across runs):** [_shared/triage-rules.md](_shared/triage-rules.md), [_shared/mail-rules.md](_shared/mail-rules.md), [_shared/schema.md](_shared/schema.md), `_templates/`, `_tools/`
- **Product (updated each run):** `mail/`, `stages/*/output/`, generated `_index.md` files
- **Views:** [01_Triage.base](01_Triage.base) (triage queue and note embeds), [02_Board.md](02_Board.md) (coordination board)
- **Machine-local state (Dropbox-ignored):** `.local/config.toml`, `.local/state.sqlite`, provider credentials
