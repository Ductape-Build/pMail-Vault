# pMail-Vault

CLI and ICM-structured Obsidian vault template for syncing personal email and BuildTrack records, queuing human-reviewed triage proposals, and applying approved actions.

## Where things live

| Path | What it holds |
|---|---|
| `src/pmail/` | Python CLI package (`sync`, `sync-bt`, `queue`, `apply`, `init`) |
| `bin/` | Executable wrappers and cron entry points |
| `template/` | Blank Obsidian + ICM vault scaffold stamped by `pmail init` |
| `tests/` | Automated unit and integration tests |
| `README.md` | Install, `pmail init`, Obsidian Bases setup, and cron usage |

## Route by task

| If you are | Go to | Then check |
|---|---|---|
| Editing vault structure, contracts, rules, or templates | [template/AGENTS.md](template/AGENTS.md) | `python3 -I template/_tools/links.py template` |
| Reading setup or usage docs | [README.md](README.md) | Matches CLI flags and vault paths |
| Changing sync, triage queue, or apply code | `src/pmail/` | Run the test suite in `tests/` |
| Changing CLI wrappers or cron runners | `bin/` | Verify exit codes and `.local/` isolation |

## Vault template invariants

- `template/` is the reusable blank method; never commit personal mail, credentials, or `.local/` state into it.
- Keep `AGENTS.md` files routing-only (under 60 lines) and preserve `CLAUDE.md` (`@AGENTS.md`) and `GEMINI.md` (`@./AGENTS.md`) as one-line pointers.
- Re-run `python3 -I template/_tools/links.py template` after any change to links, contracts, or reference files.
