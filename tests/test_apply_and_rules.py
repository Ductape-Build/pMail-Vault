from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from pmail.buildtrack import BuildTrackAdapter
from pmail.cli import main as cli_main
from pmail.domain import MailRule, RawMessage, evaluate_rules, match_rule
from pmail.frontmatter import parse_thread_note, parse_yaml_frontmatter, update_frontmatter_in_place
from pmail.providers.fixture import FixtureProvider
from pmail.rules import append_mute_rule, append_rule, load_mail_rules
from pmail.store import StateStore
from pmail.vault import (
    apply_vault,
    init_vault,
    load_config,
    purge_muted_notes,
    rebuild_index,
    save_config,
    sync_vault,
)


def _read_raw_frontmatter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    end = text.index("\n---", 4)
    return parse_yaml_frontmatter(text[4:end])


def _make_recording_runner(
    *,
    fail_on_tool: str | None = None,
) -> tuple[list[tuple[str, dict[str, Any], list[str]]], Any]:
    calls: list[tuple[str, dict[str, Any], list[str]]] = []

    def runner(cmd: list[str]) -> tuple[int, str, str]:
        # Expected shape: [<cli>, "call", <tool_name>, "--json", <payload_json>, "--label", ...]
        tool_name = cmd[cmd.index("call") + 1]
        payload = json.loads(cmd[cmd.index("--json") + 1])
        calls.append((tool_name, payload, list(cmd)))
        if fail_on_tool and tool_name == fail_on_tool:
            return 1, "", f"simulated failure in {tool_name}"
        return 0, json.dumps({"id": f"rec-{len(calls)}"}), ""

    return calls, runner


class ApplyAndRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        init_vault(self.vault)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_thread(self, filename: str, content: str) -> Path:
        path = self.vault / "mail" / filename
        path.write_text(content, encoding="utf-8")
        return path

    def test_apply_dry_run_reports_without_mutating_files_sqlite_or_buildtrack(self) -> None:
        approve_md = """---
type: email-thread
thread_id: thr-dry-1
subject: Countertop Quote
status: approve
from_email: stone@vendor.example
last_date: "2026-12-06T10:00:00Z"
last_message_id: m-dry-1
---

# Countertop Quote

> [!important] Agent Proposal
> - [x] log_note | [[Kitchen Remodel]] | 2026-12-06: Slab priced at $6,400.
> - [ ] create_task | [[Kitchen Remodel]] | Unchecked follow-up.

## Thread
"""
        mute_md = """---
type: email-thread
thread_id: thr-dry-2
subject: Weekly Promo Blast
status: mute
from_email: promos@spam.example
last_date: "2026-12-06T09:00:00Z"
---

# Weekly Promo Blast

## Thread
"""
        p_approve = self._write_thread("2026-12-06-countertop-quote-aaaa1111.md", approve_md)
        p_mute = self._write_thread("2026-12-06-weekly-promo-bbbb2222.md", mute_md)
        rules_path = self.vault / "_shared" / "mail-rules.md"
        rules_before = rules_path.read_text(encoding="utf-8")

        calls, runner = _make_recording_runner()
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=runner)

        res = apply_vault(self.vault, bt_adapter=adapter, dry_run=True)

        self.assertEqual(res.errors, ())
        self.assertEqual(res.processed_threads, 2)
        self.assertEqual(res.applied_actions, 1)
        self.assertEqual(res.skipped_actions, 0)
        self.assertEqual(res.muted_threads, 1)
        self.assertEqual(res.triaged_threads, 1)

        # Nothing was mutated and BuildTrack runner was never invoked.
        self.assertEqual(calls, [])
        self.assertEqual(p_approve.read_text(encoding="utf-8"), approve_md)
        self.assertEqual(p_mute.read_text(encoding="utf-8"), mute_md)
        self.assertEqual(rules_path.read_text(encoding="utf-8"), rules_before)
        self.assertFalse((self.vault / "stages" / "03_apply" / "output" / "check.md").exists())
        with StateStore.for_vault(self.vault) as store:
            self.assertEqual(store.list_threads(), [])
            cnt = store.conn.execute("SELECT COUNT(*) FROM applied_actions").fetchone()[0]
            self.assertEqual(cnt, 0)

    def test_apply_executes_checked_only_flips_to_triaged_and_writes_pass_check(self) -> None:
        # Mirror a BuildTrack project so target wikilink resolves to bt_id.
        adapter_mirror = BuildTrackAdapter(cli_path="buildtrack", runner=lambda cmd: (0, "[]", ""))
        adapter_mirror.mirror_references(
            self.vault,
            data_loader=lambda: {
                "jobs": [{"id": "job-9", "name": "oak street job", "status": "active"}],
                "projects": [{"id": "proj-42", "name": "kitchen remodel", "status": "active"}],
                "contacts": [],
            },
        )

        approve_md = """---
type: email-thread
thread_id: thr-apply-1
subject: Kitchen Cabinet Sign-off
status: approve
from_email: cabinets@millwork.example
from_name: Millwork Co
last_date: "2026-12-06T12:00:00Z"
last_message_id: m-cab-1
---

# Kitchen Cabinet Sign-off

> [!important] Agent Proposal
> - [x] log_note | [[Kitchen Remodel]] | 2026-12-06: Shop drawings approved by client.
> - [ ] create_task | [[Kitchen Remodel]] | Unchecked task must be skipped.
> - [x] create_task | [[Kitchen Remodel]] | Confirm hinge finish with Millwork Co.
> - [x] update_waiting_on | [[Kitchen Remodel]] | party: waiting on revised ship date
> - [x] flag_change_order | [[Oak Street Job]] | Add $950 for soft-close pantry pullouts.
> - [x] link_thread | [[Kitchen Remodel]] | Cabinet shop drawing approval chain.

## Thread

<!-- msg:111122223333444455556666 -->
### 2026-12-06T12:00:00Z — Millwork Co <cabinets@millwork.example>

Drawings approved.
"""
        review_md = """---
type: email-thread
thread_id: thr-review-1
subject: Still Pending Human Review
status: review
from_email: someone@example.com
last_date: "2026-12-06T11:00:00Z"
---

# Still Pending Human Review

> [!important] Agent Proposal
> - [x] log_note | [[Kitchen Remodel]] | Must NOT execute while status is review.

## Thread
"""
        p_approve = self._write_thread("2026-12-06-kitchen-cabinet-sign-off-11111111.md", approve_md)
        p_review = self._write_thread("2026-12-06-still-pending-22222222.md", review_md)

        calls, runner = _make_recording_runner()
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=runner)

        res = apply_vault(self.vault, bt_adapter=adapter)
        self.assertEqual(res.errors, ())
        self.assertEqual(res.processed_threads, 1)
        self.assertEqual(res.applied_actions, 5)
        self.assertEqual(res.skipped_actions, 0)
        self.assertEqual(res.triaged_threads, 1)

        # Verify exact tools invoked and that unchecked item was skipped.
        self.assertEqual(
            [tool for tool, _, _ in calls],
            ["add_note", "create_task", "update_project", "add_note", "add_note"],
        )
        self.assertEqual(calls[0][1]["about"], [{"collection": "projects", "id": "proj-42"}])
        self.assertEqual(calls[1][1]["projectId"], "proj-42")
        self.assertEqual(calls[1][1]["name"], "Confirm hinge finish with Millwork Co.")
        self.assertEqual(calls[2][1]["projectId"], "proj-42")
        self.assertEqual(calls[2][1]["waitingOn"]["who"], "party")
        self.assertEqual(calls[3][1]["about"], [{"collection": "jobs", "id": "job-9"}])
        self.assertEqual(calls[3][1]["kind"], "decision")
        self.assertIn("[Change Order Flag]", calls[3][1]["body"])
        self.assertIn("[Linked Thread: Kitchen Cabinet Sign-off]", calls[4][1]["body"])

        # Approved thread flipped to triaged with synced_at and triaged_at; review thread untouched.
        raw_fm = _read_raw_frontmatter(p_approve)
        self.assertEqual(raw_fm["status"], "triaged")
        self.assertTrue(str(raw_fm.get("synced_at", "")).endswith("Z"))
        self.assertTrue(str(raw_fm.get("triaged_at", "")).endswith("Z"))
        self.assertEqual(p_review.read_text(encoding="utf-8"), review_md)

        check_path = self.vault / "stages" / "03_apply" / "output" / "check.md"
        self.assertTrue(check_path.is_file())
        self.assertEqual(check_path.read_text(encoding="utf-8").splitlines()[0], "pass")

    def test_apply_idempotency_prevents_duplicate_execution_on_retry(self) -> None:
        note_md = """---
type: email-thread
thread_id: thr-idem-1
subject: Framing Inspection
status: approve
from_email: county@permits.example
last_date: "2026-12-06T13:00:00Z"
last_message_id: m-idem-1
---

# Framing Inspection

> [!important] Agent Proposal
> - [x] log_note | [[Oak Street Addition]] | 2026-12-06: Framing inspection passed.

## Thread
"""
        note_path = self._write_thread("2026-12-06-framing-inspection-33333333.md", note_md)
        calls, runner = _make_recording_runner()
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=runner)

        first = apply_vault(self.vault, bt_adapter=adapter)
        self.assertEqual(first.applied_actions, 1)
        self.assertEqual(first.skipped_actions, 0)
        self.assertEqual(len(calls), 1)

        # Simulate crash/retry: flip status back to approve with the exact same checked item.
        reopened = update_frontmatter_in_place(note_path.read_text(encoding="utf-8"), {"status": "approve"})
        note_path.write_text(reopened, encoding="utf-8")

        second = apply_vault(self.vault, bt_adapter=adapter)
        self.assertEqual(second.errors, ())
        self.assertEqual(second.applied_actions, 0)
        self.assertEqual(second.skipped_actions, 1)
        self.assertEqual(second.triaged_threads, 1)
        self.assertEqual(len(calls), 1)  # BuildTrack runner NOT called a second time.

        fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
        self.assertEqual(fm.status, "triaged")

    def test_apply_leaves_thread_in_approve_when_action_fails(self) -> None:
        note_md = """---
type: email-thread
thread_id: thr-fail-1
subject: Broken Action
status: approve
from_email: a@example.com
last_date: "2026-12-06T13:00:00Z"
---

# Broken Action

> [!important] Agent Proposal
> - [x] create_task | [[Kitchen Remodel]] | Failing task call.

## Thread
"""
        note_path = self._write_thread("2026-12-06-broken-action-44444444.md", note_md)
        _, runner = _make_recording_runner(fail_on_tool="create_task")
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=runner)

        res = apply_vault(self.vault, bt_adapter=adapter)
        self.assertEqual(len(res.errors), 1)
        self.assertEqual(res.applied_actions, 0)
        self.assertEqual(res.triaged_threads, 0)

        fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
        self.assertEqual(fm.status, "approve")

        check_first = (self.vault / "stages" / "03_apply" / "output" / "check.md").read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(check_first.startswith("fail:"))

    def test_status_mute_appends_rule_idempotently_and_auto_mutes_future_sync(self) -> None:
        mute_note_1 = """---
type: email-thread
thread_id: thr-mute-1
subject: Daily Newsletter #1
status: mute
from_email: News@NoisyVendor.Example
last_date: "2026-12-05T08:00:00Z"
---

# Daily Newsletter #1

## Thread
"""
        mute_note_2 = """---
type: email-thread
thread_id: thr-mute-2
subject: Daily Newsletter #2
status: mute
from_email: news@noisyvendor.example
last_date: "2026-12-05T09:00:00Z"
---

# Daily Newsletter #2

## Thread
"""
        p1 = self._write_thread("2026-12-05-newsletter-1-aaaa0001.md", mute_note_1)
        p2 = self._write_thread("2026-12-05-newsletter-2-aaaa0002.md", mute_note_2)

        calls, runner = _make_recording_runner()
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=runner)
        res = apply_vault(self.vault, bt_adapter=adapter)

        self.assertEqual(res.errors, ())
        self.assertEqual(res.muted_threads, 2)
        self.assertEqual(calls, [])

        # Both notes flipped to muted with synced_at.
        self.assertEqual(_read_raw_frontmatter(p1)["status"], "muted")
        self.assertEqual(_read_raw_frontmatter(p2)["status"], "muted")
        self.assertTrue(str(_read_raw_frontmatter(p1).get("synced_at", "")).endswith("Z"))

        # Exactly one rule row in _shared/mail-rules.md (no duplicates).
        rules_path = self.vault / "_shared" / "mail-rules.md"
        rules = load_mail_rules(rules_path)
        matching = [r for r in rules if r.field == "from" and r.pattern.lower() == "news@noisyvendor.example"]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].effect, "mute")
        self.assertFalse(append_mute_rule(rules_path, "NEWS@noisyvendor.example"))

        # Subsequent sync_vault auto-mutes brand-new mail from that sender.
        fixture_path = self.root / "future.json"
        fixture_path.write_text(
            json.dumps(
                {
                    "messages": [
                        {
                            "message_id": "m-noisy-3",
                            "thread_id": "thr-mute-3",
                            "sent_at": "2026-12-06T08:00:00Z",
                            "from_email": "news@noisyvendor.example",
                            "subject": "Daily Newsletter #3",
                            "body_text": "More offers!",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        sync_res = sync_vault(self.vault, FixtureProvider(fixture_path))
        self.assertEqual(sync_res.errors, ())
        self.assertEqual(sync_res.created_threads, 1)
        self.assertEqual(sync_res.muted_threads, 1)

        # Default write_muted_notes=False: thr-mute-3 is muted in SQLite without creating a mail/*.md file.
        disk_tids = {
            parse_thread_note(p.read_text(encoding="utf-8"))[0].thread_id
            for p in self.vault.glob("mail/*.md")
        }
        self.assertNotIn("thr-mute-3", disk_tids)
        with StateStore.for_vault(self.vault) as store:
            row3 = store.get_thread("thr-mute-3")
            self.assertIsNotNone(row3)
            assert row3 is not None
            self.assertEqual(row3["status"], "muted")
            self.assertEqual(row3["file_relpath"], ".muted/thr-mute-3")

        # When write_muted_notes=True, a subsequent muted thread writes a mail/*.md file with status: muted.
        cfg = load_config(self.vault)
        cfg.write_muted_notes = True
        save_config(self.vault, cfg)
        fixture_path_2 = self.root / "future2.json"
        fixture_path_2.write_text(
            json.dumps(
                {
                    "messages": [
                        {
                            "message_id": "m-noisy-4",
                            "thread_id": "thr-mute-4",
                            "sent_at": "2026-12-06T09:00:00Z",
                            "from_email": "news@noisyvendor.example",
                            "subject": "Daily Newsletter #4",
                            "body_text": "Even more offers!",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with StateStore.for_vault(self.vault) as store:
            store.set_sync_value("cursor:fixture", "0")
        sync_res_2 = sync_vault(self.vault, FixtureProvider(fixture_path_2))
        self.assertEqual(sync_res_2.errors, ())
        self.assertEqual(sync_res_2.muted_threads, 1)
        new_note = next(
            p
            for p in self.vault.glob("mail/*.md")
            if parse_thread_note(p.read_text(encoding="utf-8"))[0].thread_id == "thr-mute-4"
        )
        fm_new, _, _ = parse_thread_note(new_note.read_text(encoding="utf-8"))
        self.assertEqual(fm_new.status, "muted")

    def test_keep_rule_precedence_and_append_rule_idempotency(self) -> None:
        rules_path = self.vault / "_shared" / "mail-rules.md"
        self.assertTrue(append_rule(rules_path, "domain", "vendor.example", "mute"))
        self.assertFalse(append_rule(rules_path, "domain", "@VENDOR.EXAMPLE", "mute"))
        self.assertTrue(append_rule(rules_path, "from", "vip@vendor.example", "keep"))
        self.assertFalse(append_rule(rules_path, "from", "VIP@vendor.example", "keep"))
        self.assertTrue(append_rule(rules_path, "subject", "*Permit*", "project", "[[City Permits]]"))

        rules = load_mail_rules(rules_path)
        vip_bulk = RawMessage(
            message_id="m-vip",
            thread_id="t-vip",
            sent_at="2026-12-06T10:00:00Z",
            from_email="vip@vendor.example",
            subject="Updated Permit Schedule",
            is_bulk=True,
        )
        matched = match_rule(vip_bulk, rules)
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched.effect, "keep")

        should_mute, project = evaluate_rules(vip_bulk, rules, auto_mute_bulk=True)
        self.assertFalse(should_mute)
        self.assertEqual(project, "[[City Permits]]")

        other_vendor = RawMessage(
            message_id="m-other",
            thread_id="t-other",
            sent_at="2026-12-06T10:05:00Z",
            from_email="sales@vendor.example",
            subject="Sale",
        )
        should_mute_other, _ = evaluate_rules(other_vendor, rules, auto_mute_bulk=True)
        self.assertTrue(should_mute_other)

    def test_cli_mute_and_purge_muted_preserve_sqlite_history(self) -> None:
        fixture_path = self.root / "cli_mute.json"
        fixture_path.write_text(
            json.dumps(
                {
                    "messages": [
                        {
                            "message_id": "m-cli-1",
                            "thread_id": "thr-cli-1",
                            "sent_at": "2026-12-06T09:00:00Z",
                            "from_email": "deals@spam.example",
                            "subject": "Promo 1",
                            "body_text": "Buy things.",
                        },
                        {
                            "message_id": "m-cli-2",
                            "thread_id": "thr-cli-2",
                            "sent_at": "2026-12-06T09:30:00Z",
                            "from_email": "owner@client.example",
                            "subject": "Real Project Email",
                            "body_text": "Approved.",
                        },
                        {
                            "message_id": "m-cli-3",
                            "thread_id": "thr-cli-3",
                            "sent_at": "2026-12-06T10:00:00Z",
                            "from_email": "newsletter@other.example",
                            "subject": "Already Muted Note",
                            "body_text": "Old digest.",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        sync_vault(self.vault, FixtureProvider(fixture_path))
        self.assertEqual(len(list(self.vault.glob("mail/*.md"))), 3)

        # Mark thr-cli-3 as status: muted on disk to test purge-muted.
        for p in self.vault.glob("mail/*.md"):
            md = p.read_text(encoding="utf-8")
            fm, _, _ = parse_thread_note(md)
            if fm.thread_id == "thr-cli-3":
                p.write_text(update_frontmatter_in_place(md, {"status": "muted"}), encoding="utf-8")

        # 1. pmail mute with default write_muted_notes=False adds rule, mutes in SQLite, removes .md file.
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--vault",
                    str(self.vault),
                    "mute",
                    "spam.example",
                    "--field",
                    "domain",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        mute_out = json.loads(buf.getvalue())
        self.assertTrue(mute_out["rule_added"])
        self.assertEqual(mute_out["muted_threads"], 1)
        self.assertEqual(mute_out["removed_notes"], 1)

        rules = load_mail_rules(self.vault / "_shared" / "mail-rules.md")
        self.assertIn(MailRule(field="domain", pattern="spam.example", effect="mute"), rules)

        # 2. pmail mute --effect keep adds allowlist rule without removing existing notes.
        buf_keep = io.StringIO()
        with redirect_stdout(buf_keep):
            rc_keep = cli_main(
                [
                    "--vault",
                    str(self.vault),
                    "mute",
                    "owner@client.example",
                    "--effect",
                    "keep",
                    "--json",
                ]
            )
        self.assertEqual(rc_keep, 0)
        keep_out = json.loads(buf_keep.getvalue())
        self.assertTrue(keep_out["rule_added"])
        self.assertEqual(keep_out["muted_threads"], 0)
        self.assertEqual(keep_out["removed_notes"], 0)

        # 3. pmail purge-muted deletes remaining status: muted note (thr-cli-3) while preserving SQLite history.
        buf_purge = io.StringIO()
        with redirect_stdout(buf_purge):
            rc_purge = cli_main(["--vault", str(self.vault), "purge-muted", "--json"])
        self.assertEqual(rc_purge, 0)
        purge_out = json.loads(buf_purge.getvalue())
        self.assertEqual(purge_out["purged_notes"], 1)

        # Only thr-cli-2 remains on disk in mail/.
        remaining_tids = [
            parse_thread_note(p.read_text(encoding="utf-8"))[0].thread_id
            for p in self.vault.glob("mail/*.md")
        ]
        self.assertEqual(remaining_tids, ["thr-cli-2"])

        # All 3 threads and all 3 messages remain intact in SQLite, and rebuild_index preserves .muted/ rows.
        rebuild_index(self.vault)
        with StateStore.for_vault(self.vault) as store:
            t1 = store.get_thread("thr-cli-1")
            t2 = store.get_thread("thr-cli-2")
            t3 = store.get_thread("thr-cli-3")
            self.assertIsNotNone(t1)
            self.assertIsNotNone(t2)
            self.assertIsNotNone(t3)
            assert t1 is not None and t2 is not None and t3 is not None
            self.assertEqual(t1["status"], "muted")
            self.assertEqual(t1["file_relpath"], ".muted/thr-cli-1")
            self.assertEqual(t2["status"], "new")
            self.assertEqual(t3["status"], "muted")
            self.assertEqual(t3["file_relpath"], ".muted/thr-cli-3")
            msg_count = store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            self.assertEqual(msg_count, 3)

        # Re-running purge_muted_notes when none remain returns 0 cleanly.
        self.assertEqual(purge_muted_notes(self.vault), 0)

    def test_mirror_references_writes_title_case_embeds_prunes_and_rebuilds_indexes(self) -> None:
        adapter = BuildTrackAdapter(cli_path="buildtrack", runner=lambda cmd: (0, "[]", ""))

        first_data = {
            "jobs": [
                {"id": "j-1", "name": "oak street kitchen remodel", "status": "active", "address": "123 Oak St"},
                {"id": "j-2", "name": "maple deck addition", "status": "bidding"},
            ],
            "projects": [
                {"id": "p-1", "name": "permit and structural review", "status": "active"},
            ],
            "contacts": [
                {"id": "c-1", "firstName": "jane", "lastName": "doe", "email": "jane@doe.example"},
                {"id": "c-2", "name": "Apex Electric LLC", "email": "office@apex.example", "trade": "Electrical"},
            ],
        }
        r1 = adapter.mirror_references(self.vault, data_loader=lambda: first_data)
        self.assertEqual(r1["jobs"], 2)
        self.assertEqual(r1["projects"], 1)
        self.assertEqual(r1["contacts"], 2)
        self.assertEqual(r1["written"], 5)
        self.assertEqual(r1["removed"], 0)

        job_note = self.vault / "_ref" / "buildtrack" / "jobs" / "Oak Street Kitchen Remodel.md"
        removed_job = self.vault / "_ref" / "buildtrack" / "jobs" / "Maple Deck Addition.md"
        proj_note = self.vault / "_ref" / "buildtrack" / "projects" / "Permit and Structural Review.md"
        contact_note = self.vault / "_ref" / "buildtrack" / "contacts" / "Jane Doe.md"
        apex_note = self.vault / "_ref" / "buildtrack" / "contacts" / "Apex Electric LLC.md"

        for p in (job_note, removed_job, proj_note, contact_note, apex_note):
            self.assertTrue(p.is_file(), f"Expected mirror file {p}")
            body = p.read_text(encoding="utf-8")
            self.assertIn("![[01_Triage.base#For This Note]]", body)

        # _index.md files regenerated and list mirrored records.
        jobs_index = (self.vault / "_ref" / "buildtrack" / "jobs" / "_index.md").read_text(encoding="utf-8")
        self.assertIn("Oak Street Kitchen Remodel", jobs_index)
        self.assertIn("Maple Deck Addition", jobs_index)
        contacts_index = (self.vault / "_ref" / "buildtrack" / "contacts" / "_index.md").read_text(encoding="utf-8")
        self.assertIn("Jane Doe", contacts_index)

        # Second mirror removes Maple Deck Addition -> pruned from disk and _index.md regenerated.
        second_data = {
            "jobs": [
                {"id": "j-1", "name": "oak street kitchen remodel", "status": "active", "address": "123 Oak St"},
            ],
            "projects": first_data["projects"],
            "contacts": first_data["contacts"],
        }
        r2 = adapter.mirror_references(self.vault, data_loader=lambda: second_data)
        self.assertEqual(r2["removed"], 1)
        self.assertFalse(removed_job.exists())
        self.assertTrue(job_note.is_file())
        jobs_index_after = (self.vault / "_ref" / "buildtrack" / "jobs" / "_index.md").read_text(encoding="utf-8")
        self.assertIn("Oak Street Kitchen Remodel", jobs_index_after)
        self.assertNotIn("Maple Deck Addition", jobs_index_after)


if __name__ == "__main__":
    unittest.main()
