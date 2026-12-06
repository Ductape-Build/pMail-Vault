from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC = str(_REPO_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from pmail.frontmatter import parse_thread_note, update_frontmatter_in_place

_BIN_PMAIL = _REPO_ROOT / "bin" / "pmail"
_TICK_PATH_RE = re.compile(r"`([^`\s]+)`")


def _run_cmd(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _write_stub_buildtrack_cli(path: Path, log_path: Path) -> Path:
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path

log_file = Path({str(log_path)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

print(json.dumps({{"note": {{"id": "bt-note-1"}}}}))
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class IcmWalkTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.bt_log = self.root / "bt_calls.jsonl"
        self.bt_stub = _write_stub_buildtrack_cli(self.root / "stub-buildtrack", self.bt_log)

        self.mail_fixture = self.root / "mail_fixture.json"
        self.mail_fixture.write_text(
            json.dumps(
                {
                    "messages": [
                        {
                            "message_id": "m-walk-1@vendor.example",
                            "thread_id": "thr-walk-1",
                            "sent_at": "2026-12-06T09:00:00Z",
                            "from_email": "cabinets@millwork.example",
                            "from_name": "Millwork Co",
                            "subject": "Kitchen Remodel Cabinet Delivery",
                            "body_text": "Cabinets ship Thursday morning.",
                        },
                        {
                            "message_id": "m-walk-2@promo.example",
                            "thread_id": "thr-walk-2",
                            "sent_at": "2026-12-06T09:30:00Z",
                            "from_email": "deals@blast.example",
                            "from_name": "Deals Blast",
                            "subject": "Flash Sale on Safety Vests",
                            "body_text": "Click here for 20% off.",
                        },
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        self.bt_fixture = self.root / "bt_fixture.json"
        self.bt_fixture.write_text(
            json.dumps(
                {
                    "jobs": [
                        {"id": "job-101", "name": "Oak Street Kitchen", "status": "active", "address": "101 Oak St"}
                    ],
                    "projects": [
                        {"id": "proj-201", "name": "Kitchen Remodel", "status": "active"}
                    ],
                    "contacts": [
                        {"id": "per-301", "firstName": "Millwork", "lastName": "Lead", "email": "cabinets@millwork.example"}
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_cli_lifecycle_and_icm_walk_invariants(self) -> None:
        # 1. Stamp fresh vault via real bin/pmail subprocess.
        init_proc = _run_cmd(
            [
                str(_BIN_PMAIL),
                "init",
                str(self.vault),
                "--provider",
                "fixture",
                "--fixture",
                str(self.mail_fixture),
                "--buildtrack-cli",
                str(self.bt_stub),
                "--mailbox",
                "owner@example.com",
                "--json",
            ],
            cwd=self.root,
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr or init_proc.stdout)
        init_data = json.loads(init_proc.stdout)
        self.assertEqual(Path(init_data["vault_dir"]), self.vault.resolve())

        # 2. Mirror BuildTrack references via bin/pmail sync-bt.
        sync_bt = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "sync-bt", "--fixture", str(self.bt_fixture), "--json"],
            cwd=self.vault,
        )
        self.assertEqual(sync_bt.returncode, 0, sync_bt.stderr or sync_bt.stdout)
        bt_data = json.loads(sync_bt.stdout)
        self.assertEqual(bt_data["jobs"], 1)
        self.assertEqual(bt_data["projects"], 1)
        self.assertEqual(bt_data["contacts"], 1)

        # 3. Pull mail via bin/pmail sync.
        sync_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "sync", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(sync_proc.returncode, 0, sync_proc.stderr or sync_proc.stdout)
        sync_data = json.loads(sync_proc.stdout)
        self.assertEqual(sync_data["created_threads"], 2)
        self.assertEqual(sync_data["errors"], [])

        # 4. List queued new threads via bin/pmail queue.
        queue_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "queue", "--status", "new", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(queue_proc.returncode, 0, queue_proc.stderr or queue_proc.stdout)
        queued = json.loads(queue_proc.stdout)
        self.assertEqual(len(queued), 2)

        # Simulate stage 02_triage + human review: approve one thread with a checked action, mute the other.
        for rel in queued:
            note_path = self.vault / rel
            text = note_path.read_text(encoding="utf-8")
            fm, _, _ = parse_thread_note(text)
            if fm.thread_id == "thr-walk-1":
                updated = update_frontmatter_in_place(
                    text,
                    {
                        "status": "approve",
                        "bucket": "fyi",
                        "project": "[[Kitchen Remodel]]",
                        "summary": "Cabinets ship Thursday morning.",
                    },
                )
                proposal_block = (
                    "\n> [!important] Agent Proposal\n"
                    "> - [x] log_note | [[Kitchen Remodel]] | 2026-12-06: Cabinets ship Thursday morning.\n"
                )
                updated = updated.replace("\n## Thread\n", f"{proposal_block}\n## Thread\n", 1)
                note_path.write_text(updated, encoding="utf-8")
            elif fm.thread_id == "thr-walk-2":
                updated = update_frontmatter_in_place(text, {"status": "mute"})
                note_path.write_text(updated, encoding="utf-8")

        # 5. Apply approved actions & mute rules via bin/pmail apply.
        apply_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "apply", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr or apply_proc.stdout)
        apply_data = json.loads(apply_proc.stdout)
        self.assertEqual(apply_data["applied_actions"], 1)
        self.assertEqual(apply_data["triaged_threads"], 1)
        self.assertEqual(apply_data["muted_threads"], 1)
        self.assertEqual(apply_data["errors"], [])
        self.assertTrue(self.bt_log.is_file())

        # 6. Inspect vault status via bin/pmail status.
        status_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "status", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(status_proc.returncode, 0, status_proc.stderr or status_proc.stdout)
        status_data = json.loads(status_proc.stdout)
        self.assertEqual(status_data["status_counts"], {"muted": 1, "triaged": 1})
        self.assertEqual(status_data["checks"]["01_ingest"], "pass")
        self.assertEqual(status_data["checks"]["03_apply"], "pass")

        # 7. Rebuild index via bin/pmail rebuild.
        rebuild_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "rebuild", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(rebuild_proc.returncode, 0, rebuild_proc.stderr or rebuild_proc.stdout)
        rebuild_data = json.loads(rebuild_proc.stdout)
        self.assertEqual(rebuild_data["threads_indexed"], 2)

        # 8. Validate links via bin/pmail check AND direct python3 -I _tools/links.py.
        check_proc = _run_cmd(
            [str(_BIN_PMAIL), "--vault", str(self.vault), "check", "--json"],
            cwd=self.vault,
        )
        self.assertEqual(check_proc.returncode, 0, check_proc.stderr or check_proc.stdout)
        check_data = json.loads(check_proc.stdout)
        self.assertTrue(check_data["passed"])
        self.assertIn("0 broken", check_data["output"])

        links_proc = _run_cmd([sys.executable, "-I", "_tools/links.py"], cwd=self.vault)
        self.assertEqual(links_proc.returncode, 0, links_proc.stderr or links_proc.stdout)
        self.assertIn("0 broken", links_proc.stdout)

        # --- ICM Walk-Test Invariants ---

        # Invariant A: AGENTS.md under 60 lines; CLAUDE.md and GEMINI.md one-line pointers.
        agents_text = (self.vault / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(agents_text.splitlines()), 60)
        self.assertEqual((self.vault / "CLAUDE.md").read_text(encoding="utf-8").strip(), "@AGENTS.md")
        self.assertEqual((self.vault / "GEMINI.md").read_text(encoding="utf-8").strip(), "@./AGENTS.md")

        # Invariant B: Every stage CONTEXT.md has Inputs, Process, Outputs, Check and stays < 8,000 tokens (~32,000 chars).
        stage_contracts = sorted((self.vault / "stages").glob("*/CONTEXT.md"))
        self.assertEqual(len(stage_contracts), 3)
        for contract_path in stage_contracts:
            contract_text = contract_path.read_text(encoding="utf-8")
            for heading in ("## Inputs", "## Process", "## Outputs", "## Check"):
                with self.subTest(stage=contract_path.parent.name, heading=heading):
                    self.assertIn(heading, contract_text)

            # Compute total stage load: AGENTS.md + stage CONTEXT.md + referenced existing L3 files under ## Inputs.
            total_chars = len(agents_text) + len(contract_text)
            in_inputs = False
            loaded_refs: set[Path] = set()
            for line in contract_text.splitlines():
                if line.startswith("## "):
                    in_inputs = line.strip() == "## Inputs"
                    continue
                if in_inputs and line.lstrip().startswith(("-", "*")):
                    for match in _TICK_PATH_RE.finditer(line):
                        rel_str = match.group(1)
                        candidate = (contract_path.parent / rel_str).resolve()
                        if not candidate.exists():
                            candidate = (self.vault / rel_str).resolve()
                        if candidate.is_file() and candidate not in loaded_refs:
                            loaded_refs.add(candidate)
                            total_chars += len(candidate.read_text(encoding="utf-8"))

            with self.subTest(stage=contract_path.parent.name, total_chars=total_chars):
                self.assertLess(total_chars, 32_000, f"Stage {contract_path} exceeds ~8k token budget")

        # Invariant C: 01_Triage.base defines all 5 required views.
        base_text = (self.vault / "01_Triage.base").read_text(encoding="utf-8")
        for view_name in ("Queue", "Waiting On", "All Mail", "Muted", "For This Note"):
            with self.subTest(view=view_name):
                self.assertRegex(base_text, rf"(?m)^\s*name:\s*{re.escape(view_name)}\s*$")

        # Invariant D: stages/01_ingest/output/check.md and stages/03_apply/output/check.md exist and start with pass.
        for stage_name in ("01_ingest", "03_apply"):
            chk = self.vault / "stages" / stage_name / "output" / "check.md"
            self.assertTrue(chk.is_file(), f"Missing {chk}")
            self.assertEqual(chk.read_text(encoding="utf-8").splitlines()[0], "pass")

        # Invariant E: Every non-pointer, non-verdict markdown note has an H1 (`# `) heading.
        pointer_names = {"CLAUDE.md", "GEMINI.md"}
        for md_path in sorted(self.vault.rglob("*.md")):
            rel_parts = md_path.relative_to(self.vault).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if md_path.name in pointer_names:
                continue
            if md_path.name == "check.md" and "output" in rel_parts:
                continue
            text = md_path.read_text(encoding="utf-8")
            with self.subTest(note=md_path.relative_to(self.vault).as_posix()):
                self.assertRegex(text, r"(?m)^# .+", f"Missing H1 heading in {md_path}")


if __name__ == "__main__":
    unittest.main()
