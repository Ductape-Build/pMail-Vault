# pMail-Vault

Obsidian vault for personal mail triage and BuildTrack coordination. ICM recipe: **Pipeline + Record Library** (declared Obsidian vault; `[[Wikilinks]]` link notes, relative paths link ICM contracts).

## Where things live

| Path | What it holds |
|---|---|
| [CONTEXT.md](CONTEXT.md) | L1 map: 3-stage pipeline, record shelves, and thread lifecycle |
| `stages/` | Pipeline contracts (`01_ingest`, `02_triage`, `03_apply`) and `output/` |
| `_shared/` | Factory rules (`triage-rules.md`, `mail-rules.md`, `schema.md`) |
| `_templates/` | Blank note stamps (`mail-thread.md`, `project.md`) |
| `_tools/` | Standard-library scripts (`links.py`, `index.py`) |
| `_ref/buildtrack/` | Read-only BuildTrack mirrors (`jobs/`, `projects/`, `contacts/`) |
| `projects/` | Working coordination project notes (Title Case) |
| `mail/` | Email thread records (kebab-case), status stored in frontmatter |
| [setup/questionnaire.md](setup/questionnaire.md) | One-time vault configuration checklist |

## Route by task

| If | Go to | Then stop at |
|---|---|---|
| Orienting to pipeline or thread states | [CONTEXT.md](CONTEXT.md) | Stage handoff |
| Pulling new mail and BuildTrack refs | [01_ingest](stages/01_ingest/CONTEXT.md) | `stages/01_ingest/output/check.md` |
| Triaging `status: new` threads | [02_triage](stages/02_triage/CONTEXT.md) | Human review in [01_Triage.base](01_Triage.base) |
| Applying `status: approve` or `mute` | [03_apply](stages/03_apply/CONTEXT.md) | `stages/03_apply/output/check.md` |
| Setting up a freshly stamped vault | [setup/questionnaire.md](setup/questionnaire.md) | `.local/config.toml` verified |
| Checking vault status | Scan `stages/*/output/check.md` and `mail/` `status:` | Report what exists on disk |

## The one rule

Nothing executes against BuildTrack or `_shared/mail-rules.md` until a human reviews the proposal in [01_Triage.base](01_Triage.base) and sets `status: approve` or `status: mute`.
