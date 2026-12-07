# Mail Rules

Deterministic routing and mute rules evaluated during `01_ingest` (`pmail sync`) and checked during `02_triage`. Stage `03_apply` appends a new `from` / `mute` row here whenever a human sets a thread to `status: mute`.

## Column guide

- **Field:** `from`, `domain`, or `subject`
- **Pattern:** case-insensitive glob pattern (`*` and `?` wildcards supported via `fnmatch`)
- **Effect:** `mute` (sets thread `status: muted`), `keep` (allowlists sender/domain/subject against auto-mute), or `project` (assigns `project` wikilink)
- **Value:** blank for `mute`/`keep`; target wikilink (e.g. `[[Project Name]]`) for `project`

## Rules

<!-- Example: | from | noreply@notifications.example.com | mute | | -->
<!-- Example: | subject | *Weekly Digest* | project | [[Ops Digest]] | -->

| Field | Pattern | Effect | Value |
| --- | --- | --- | --- |
