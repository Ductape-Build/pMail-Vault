from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from pmail.frontmatter import parse_thread_note, update_frontmatter_in_place
from pmail.providers.fixture import FixtureProvider
from pmail.store import StateStore
from pmail.vault import init_vault, rebuild_index, sync_vault


def _write_fixture(path: Path, messages: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps({"messages": messages}, indent=2), encoding="utf-8")
    return path


class InitAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name) / "vault"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_vault_stamps_files_creates_wal_sqlite_and_is_idempotent(self) -> None:
        first = init_vault(self.vault)
        self.assertTrue((self.vault / "AGENTS.md").is_file())
        self.assertTrue((self.vault / "01_Triage.base").is_file())
        self.assertTrue((self.vault / "_shared" / "mail-rules.md").is_file())
        self.assertTrue((self.vault / ".local" / "config.json").is_file())
        self.assertGreater(len(first["created_files"]), 0)

        db_path = self.vault / ".local" / "state.sqlite"
        self.assertTrue(db_path.is_file())

        # Verify WAL mode persisted on database and foreign_keys enabled on StateStore connections.
        with StateStore(db_path) as store:
            journal_mode = store.conn.execute("PRAGMA journal_mode;").fetchone()[0]
            fk_enabled = store.conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), "wal")
            self.assertEqual(int(fk_enabled), 1)

        # Create user mail note and edit _shared/mail-rules.md and .local/config.json.
        user_mail = self.vault / "mail" / "2026-12-06-custom-note-deadbeef.md"
        user_mail.write_text("# Custom Note\n\nDo not overwrite.\n", encoding="utf-8")

        rules_path = self.vault / "_shared" / "mail-rules.md"
        original_rules = rules_path.read_text(encoding="utf-8")
        custom_rules = original_rules + "\n| from | spam@junk.example | mute | |\n"
        rules_path.write_text(custom_rules, encoding="utf-8")

        cfg_path = self.vault / ".local" / "config.json"
        custom_cfg = cfg_path.read_text(encoding="utf-8").replace('"lookback_days": 14', '"lookback_days": 30')
        cfg_path.write_text(custom_cfg, encoding="utf-8")

        # Re-running init_vault must not clobber existing mail/*.md, _shared/mail-rules.md, or config.
        second = init_vault(self.vault)
        self.assertEqual(second["created_files"], [])
        self.assertIn("_shared/mail-rules.md", second["skipped_files"])
        self.assertIn(".local/config.json", second["skipped_files"])
        self.assertEqual(user_mail.read_text(encoding="utf-8"), "# Custom Note\n\nDo not overwrite.\n")
        self.assertEqual(rules_path.read_text(encoding="utf-8"), custom_rules)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), custom_cfg)


class SyncAndRebuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        init_vault(self.vault)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sync_creates_notes_skips_duplicates_and_writes_pass_check(self) -> None:
        fixture = _write_fixture(
            self.root / "mail.json",
            [
                {
                    "message_id": "m-1@client.example",
                    "thread_id": "thr-101",
                    "sent_at": "2026-12-05T10:00:00Z",
                    "from_email": "client@homeowner.example",
                    "from_name": "Claire Owner",
                    "subject": "Kitchen Island Countertop Sample",
                    "body_text": "We prefer the matte quartzite slab.",
                },
                {
                    "message_id": "m-2@vendor.example",
                    "thread_id": "thr-102",
                    "sent_at": "2026-12-05T11:30:00Z",
                    "from_email": "dispatch@lumber.example",
                    "from_name": "Lumber Yard",
                    "subject": "Framing Package Delivery",
                    "body_text": "Truck arrives Tuesday at 7:30 AM.",
                },
            ],
        )
        provider = FixtureProvider(fixture)

        res1 = sync_vault(self.vault, provider)
        self.assertEqual(res1.errors, ())
        self.assertEqual(res1.fetched_messages, 2)
        self.assertEqual(res1.new_messages, 2)
        self.assertEqual(res1.created_threads, 2)
        self.assertEqual(res1.updated_threads, 0)

        mail_files = sorted(self.vault.glob("mail/*.md"))
        self.assertEqual(len(mail_files), 2)

        check_path = self.vault / "stages" / "01_ingest" / "output" / "check.md"
        self.assertTrue(check_path.is_file())
        self.assertEqual(check_path.read_text(encoding="utf-8").splitlines()[0], "pass")

        # Repeat run on the exact same fixture skips everything.
        res2 = sync_vault(self.vault, provider)
        self.assertEqual(res2.errors, ())
        self.assertEqual(res2.fetched_messages, 0)
        self.assertEqual(res2.new_messages, 0)
        self.assertEqual(res2.created_threads, 0)
        self.assertEqual(res2.updated_threads, 0)

        # Even if cursor is cleared, SQLite messages table prevents duplicate re-recording.
        with StateStore.for_vault(self.vault) as store:
            store.set_sync_value("cursor:fixture", "0")
        res3 = sync_vault(self.vault, provider)
        self.assertEqual(res3.fetched_messages, 2)
        self.assertEqual(res3.new_messages, 0)
        self.assertEqual(res3.created_threads, 0)
        self.assertEqual(res3.updated_threads, 0)

    def test_sync_appends_reply_and_reopens_triaged_thread(self) -> None:
        fixture_path = self.root / "replies.json"
        initial_messages = [
            {
                "message_id": "m-10@sub.example",
                "thread_id": "thr-elec",
                "sent_at": "2026-12-04T09:00:00Z",
                "from_email": "sparky@electric.example",
                "from_name": "Sam Electric",
                "subject": "Panel Rough-In Inspection",
                "body_text": "Rough-in passed yesterday.",
            }
        ]
        _write_fixture(fixture_path, initial_messages)
        provider = FixtureProvider(fixture_path)
        sync_vault(self.vault, provider)

        note_files = list(self.vault.glob("mail/*.md"))
        self.assertEqual(len(note_files), 1)
        note_path = note_files[0]

        # Simulate human triage completing at 2026-12-05T12:00:00Z.
        triaged_md = update_frontmatter_in_place(
            note_path.read_text(encoding="utf-8"),
            {
                "status": "triaged",
                "triaged_at": "2026-12-05T12:00:00Z",
                "summary": "Rough-in passed.",
            },
        )
        note_path.write_text(triaged_md, encoding="utf-8")

        # Add a newer reply (Dec 6) to the fixture; sync should append to same note and reopen to new.
        updated_messages = [
            *initial_messages,
            {
                "message_id": "m-11@sub.example",
                "thread_id": "thr-elec",
                "sent_at": "2026-12-06T08:15:00Z",
                "from_email": "sparky@electric.example",
                "from_name": "Sam Electric",
                "subject": "Re: Panel Rough-In Inspection",
                "body_text": "Inspector asked for one extra arc-fault breaker.",
            },
        ]
        _write_fixture(fixture_path, updated_messages)
        res = sync_vault(self.vault, provider)

        self.assertEqual(res.errors, ())
        self.assertEqual(res.new_messages, 1)
        self.assertEqual(res.created_threads, 0)
        self.assertEqual(res.updated_threads, 1)
        self.assertEqual(res.reopened_threads, 1)

        # Still only one file for the thread.
        self.assertEqual(len(list(self.vault.glob("mail/*.md"))), 1)
        fm, _, body = parse_thread_note(note_path.read_text(encoding="utf-8"))
        self.assertEqual(fm.status, "new")
        self.assertEqual(fm.message_count, 2)
        self.assertEqual(fm.last_message_id, "m-11@sub.example")
        self.assertIn("extra arc-fault breaker", body)
        self.assertIn("Rough-in passed yesterday.", body)
        self.assertLess(body.index("extra arc-fault breaker"), body.index("Rough-in passed yesterday."))

    def test_sync_does_not_reopen_triaged_thread_on_older_message(self) -> None:
        fixture_path = self.root / "older_reply.json"
        initial_messages = [
            {
                "message_id": "m-old-2",
                "thread_id": "thr-older",
                "sent_at": "2026-12-05T10:00:00Z",
                "from_email": "sub@example.com",
                "subject": "Concrete Pour",
                "body_text": "Pour confirmed for Friday.",
            }
        ]
        _write_fixture(fixture_path, initial_messages)
        provider = FixtureProvider(fixture_path)
        sync_vault(self.vault, provider)

        note_path = next(self.vault.glob("mail/*.md"))
        note_path.write_text(
            update_frontmatter_in_place(
                note_path.read_text(encoding="utf-8"),
                {"status": "triaged", "triaged_at": "2026-12-05T12:00:00Z"},
            ),
            encoding="utf-8",
        )

        # Backfill an earlier message (Dec 4 < triaged_at Dec 5): should append without reopening.
        _write_fixture(
            fixture_path,
            [
                *initial_messages,
                {
                    "message_id": "m-old-1",
                    "thread_id": "thr-older",
                    "sent_at": "2026-12-04T08:00:00Z",
                    "from_email": "sub@example.com",
                    "subject": "Concrete Pour",
                    "body_text": "Checking weather for Friday.",
                },
            ],
        )
        res = sync_vault(self.vault, provider)
        self.assertEqual(res.errors, ())
        self.assertEqual(res.new_messages, 1)
        self.assertEqual(res.reopened_threads, 0)
        fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
        self.assertEqual(fm.status, "triaged")

    def test_sync_applies_mute_and_project_rules_from_mail_rules_md(self) -> None:
        rules_path = self.vault / "_shared" / "mail-rules.md"
        rules_path.write_text(
            rules_path.read_text(encoding="utf-8")
            + "\n| domain | promo.example | mute | |\n"
            + "| subject | *Oak Street* | project | [[Oak Street Addition]] |\n",
            encoding="utf-8",
        )

        fixture = _write_fixture(
            self.root / "rules_mail.json",
            [
                {
                    "message_id": "m-promo",
                    "thread_id": "thr-promo",
                    "sent_at": "2026-12-06T09:00:00Z",
                    "from_email": "offers@promo.example",
                    "from_name": "Big Deals",
                    "subject": "50% Off Tools Today",
                    "body_text": "Buy now!",
                },
                {
                    "message_id": "m-oak",
                    "thread_id": "thr-oak",
                    "sent_at": "2026-12-06T09:30:00Z",
                    "from_email": "arch@studio.example",
                    "from_name": "Alex Architect",
                    "subject": "Updated Oak Street Structural Drawings",
                    "body_text": "Attached Rev 4 foundation details.",
                },
            ],
        )

        res = sync_vault(self.vault, FixtureProvider(fixture))
        self.assertEqual(res.errors, ())
        self.assertEqual(res.created_threads, 2)
        self.assertEqual(res.muted_threads, 1)

        by_tid = {}
        for p in self.vault.glob("mail/*.md"):
            fm, _, _ = parse_thread_note(p.read_text(encoding="utf-8"))
            by_tid[fm.thread_id] = fm

        self.assertEqual(by_tid["thr-promo"].status, "muted")
        self.assertEqual(by_tid["thr-oak"].status, "new")
        self.assertEqual(by_tid["thr-oak"].project, "[[Oak Street Addition]]")

    def test_rebuild_index_recovers_threads_table_from_mail_markdown(self) -> None:
        fixture = _write_fixture(
            self.root / "rebuild.json",
            [
                {
                    "message_id": "m-r1",
                    "thread_id": "thr-r1",
                    "sent_at": "2026-12-05T10:00:00Z",
                    "from_email": "one@example.com",
                    "subject": "First Thread",
                    "body_text": "Body one.",
                },
                {
                    "message_id": "m-r2",
                    "thread_id": "thr-r2",
                    "sent_at": "2026-12-06T11:00:00Z",
                    "from_email": "two@example.com",
                    "subject": "Second Thread",
                    "body_text": "Body two.",
                },
            ],
        )
        sync_vault(self.vault, FixtureProvider(fixture))

        # Edit one note's status/project directly on disk (as a user would in Obsidian) and wipe SQLite threads.
        for p in self.vault.glob("mail/*.md"):
            md = p.read_text(encoding="utf-8")
            fm, _, _ = parse_thread_note(md)
            if fm.thread_id == "thr-r2":
                p.write_text(
                    update_frontmatter_in_place(md, {"status": "review", "project": "[[Deck Rebuild]]"}),
                    encoding="utf-8",
                )

        db_path = self.vault / ".local" / "state.sqlite"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("DELETE FROM threads")
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 0)

        rebuilt = rebuild_index(self.vault)
        self.assertEqual(rebuilt["threads_indexed"], 2)

        with StateStore(db_path) as store:
            t1 = store.get_thread("thr-r1")
            t2 = store.get_thread("thr-r2")
            self.assertIsNotNone(t1)
            self.assertIsNotNone(t2)
            assert t1 is not None and t2 is not None
            self.assertEqual(t1["status"], "new")
            self.assertEqual(t2["status"], "review")
            self.assertEqual(t2["project"], "[[Deck Rebuild]]")
            self.assertEqual(store.status_counts(), {"new": 1, "review": 1})


if __name__ == "__main__":
    unittest.main()
