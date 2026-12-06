from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from pmail.domain import ProposedAction, ThreadFrontmatter, action_dedupe_key, canonical_source_ref
from pmail.frontmatter import parse_yaml_frontmatter, render_yaml_frontmatter

CommandRunner = Callable[[list[str]], tuple[int, str, str]]
DataLoader = Callable[[], Mapping[str, list[dict[str, Any]]]]

DEFAULT_BUILDTRACK_JS = Path(__file__).resolve().parents[3] / "BuildTrack" / "cli" / "dist" / "buildtrack.js"
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIKILINK_RE = re.compile(r"^\[\[([^\]|]+)(?:\|[^\]]+)?\]\]$")
_SMALL_WORDS = frozenset({"a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _title_case_filename(raw: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub(" ", raw.strip())
    words = cleaned.split()
    if not words:
        return "Untitled"
    out: list[str] = []
    for idx, word in enumerate(words):
        if any(ch.isupper() for ch in word):
            out.append(word)
        elif idx > 0 and word.lower() in _SMALL_WORDS:
            out.append(word.lower())
        else:
            out.append(word.capitalize())
    return " ".join(out)


def _strip_wikilink(target: str) -> str:
    s = target.strip()
    m = _WIKILINK_RE.match(s)
    return m.group(1).strip() if m else s


def _default_runner(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def _parse_json_list(stdout: str) -> list[dict[str, Any]]:
    text = stdout.strip()
    if not text:
        return []
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        for key in ("records", "items", "data", "results"):
            val = parsed.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _record_display_name(kind: str, rec: Mapping[str, Any]) -> str:
    if kind == "contacts":
        first = str(rec.get("firstName") or rec.get("first_name") or "").strip()
        last = str(rec.get("lastName") or rec.get("last_name") or "").strip()
        full = " ".join(p for p in (first, last) if p).strip()
        if full:
            return full
    for key in ("name", "title", "email", "id"):
        val = str(rec.get(key) or "").strip()
        if val:
            return val
    return "Untitled"


def _render_reference_note(
    kind: str,
    title: str,
    rec: Mapping[str, Any],
    synced_at: str,
) -> str:
    bt_id = str(rec.get("id") or "")
    collection = str(rec.get("_collection") or kind)
    note_type = {
        "jobs": "bt-job",
        "projects": "bt-project",
        "contacts": "bt-contact",
    }.get(kind, "bt-record")

    status = str(rec.get("status") or "")
    address = str(rec.get("address") or "")
    email = str(rec.get("email") or "")
    phone = str(rec.get("phone") or "")
    trade = str(rec.get("trade") or "")
    types_val = rec.get("types")
    roles = ", ".join(str(t) for t in types_val) if isinstance(types_val, list) else ""

    desc_parts = [p for p in (address, email, trade, roles) if p]
    description = " · ".join(desc_parts[:2])

    fm: dict[str, object] = {
        "type": note_type,
        "bt_collection": collection,
        "bt_id": bt_id,
        "title": title,
    }
    if status:
        fm["status"] = status
    if description:
        fm["description"] = description
    if email:
        fm["email"] = email
    if phone:
        fm["phone"] = phone
    if address:
        fm["address"] = address
    fm["synced_at"] = synced_at

    lines: list[str] = [
        render_yaml_frontmatter(fm),
        "",
        f"# {title}",
        "",
        "> Read-only BuildTrack mirror updated by `pmail sync-bt`.",
    ]

    meta_bullets: list[str] = []
    if bt_id:
        meta_bullets.append(f"- **BuildTrack ID:** `{collection}/{bt_id}`")
    if status:
        meta_bullets.append(f"- **Status:** {status}")
    if address:
        meta_bullets.append(f"- **Address:** {address}")
    if email:
        meta_bullets.append(f"- **Email:** {email}")
    if phone:
        meta_bullets.append(f"- **Phone:** {phone}")
    if roles:
        meta_bullets.append(f"- **Types:** {roles}")
    if trade:
        meta_bullets.append(f"- **Trade:** {trade}")

    if meta_bullets:
        lines.append("")
        lines.extend(meta_bullets)

    lines.extend(
        [
            "",
            "## Related Mail",
            "",
            "![[01_Triage.base#For This Note]]",
            "",
        ]
    )
    return "\n".join(lines)


class _BuildTrackTarget(NamedTuple):
    collection: str
    bt_id: str


def _lookup_bt_target(vault_dir: Path | None, target_name: str) -> _BuildTrackTarget | None:
    if vault_dir is None or not target_name:
        return None
    ref_root = vault_dir / "_ref" / "buildtrack"
    if not ref_root.is_dir():
        return None

    wanted = target_name.strip().lower()
    folder_defaults = {
        "jobs": "jobs",
        "projects": "projects",
        "contacts": "people",
    }
    for folder_name, default_col in folder_defaults.items():
        folder = ref_root / folder_name
        if not folder.is_dir():
            continue
        for md_file in folder.glob("*.md"):
            if md_file.name.lower() == "_index.md":
                continue
            if md_file.stem.lower() == wanted:
                text = md_file.read_text(encoding="utf-8", errors="replace")
                if text.startswith("---"):
                    end = text.find("\n---", 3)
                    if end != -1:
                        fm = parse_yaml_frontmatter(text[4:end])
                        bt_id = str(fm.get("bt_id") or "")
                        bt_col = str(fm.get("bt_collection") or default_col)
                        if bt_id:
                            return _BuildTrackTarget(bt_col, bt_id)
    return None


class BuildTrackAdapter:
    def __init__(
        self,
        cli_path: str | None = None,
        runner: CommandRunner | None = None,
        label: str = "pmail-vault",
        auto_confirm: bool = False,
    ) -> None:
        self.cli_path = (cli_path or "").strip()
        self._runner = runner or _default_runner
        self.label = label
        self.auto_confirm = auto_confirm

    def resolve_cli_cmd(self) -> list[str]:
        if self.cli_path:
            if self.cli_path.endswith((".js", ".mjs", ".cjs")):
                node = shutil.which("node") or "node"
                return [node, self.cli_path]
            return [self.cli_path]

        env_cli = os.environ.get("BUILDTRACK_CLI", "").strip()
        if env_cli:
            if env_cli.endswith((".js", ".mjs", ".cjs")):
                node = shutil.which("node") or "node"
                return [node, env_cli]
            return [env_cli]

        found = shutil.which("buildtrack")
        if found:
            return [found]

        if DEFAULT_BUILDTRACK_JS.is_file():
            node = shutil.which("node") or "node"
            return [node, str(DEFAULT_BUILDTRACK_JS)]

        return ["buildtrack"]

    def _run_cli(self, args: list[str]) -> tuple[int, str, str]:
        cmd = [*self.resolve_cli_cmd(), *args]
        return self._runner(cmd)

    def _fetch_collection(self, collection: str) -> list[dict[str, Any]]:
        code, stdout, stderr = self._run_cli(["get", collection, "--json"])
        if code != 0:
            detail = (stderr or stdout).strip() or f"exit code {code}"
            raise RuntimeError(f"buildtrack get {collection} failed: {detail}")
        records = _parse_json_list(stdout)
        for rec in records:
            rec.setdefault("_collection", collection)
        return records

    def _load_reference_data(
        self,
        data_loader: DataLoader | None = None,
        fixture_path: Path | str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        if data_loader is not None:
            raw = dict(data_loader())
        elif fixture_path is not None:
            raw = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        else:
            jobs = self._fetch_collection("jobs")
            projects = self._fetch_collection("projects")
            people = self._fetch_collection("people")
            accounts = self._fetch_collection("accounts")
            return {
                "jobs": jobs,
                "projects": projects,
                "contacts": [*people, *accounts],
            }

        jobs_out = [dict(r, _collection=r.get("_collection", "jobs")) for r in raw.get("jobs", [])]
        projects_out = [
            dict(r, _collection=r.get("_collection", "projects")) for r in raw.get("projects", [])
        ]
        contacts_out: list[dict[str, Any]] = []
        for rec in raw.get("contacts", []):
            contacts_out.append(dict(rec, _collection=rec.get("_collection", "people")))
        for rec in raw.get("people", []):
            contacts_out.append(dict(rec, _collection=rec.get("_collection", "people")))
        for rec in raw.get("accounts", []):
            contacts_out.append(dict(rec, _collection=rec.get("_collection", "accounts")))

        return {
            "jobs": jobs_out,
            "projects": projects_out,
            "contacts": contacts_out,
        }

    def mirror_references(
        self,
        vault_dir: Path,
        dry_run: bool = False,
        data_loader: DataLoader | None = None,
        fixture_path: Path | str | None = None,
    ) -> dict[str, Any]:
        vault_dir = Path(vault_dir)
        data = self._load_reference_data(data_loader=data_loader, fixture_path=fixture_path)
        synced_at = _utc_now()

        written = 0
        removed = 0
        counts: dict[str, int] = {}

        for kind in ("jobs", "projects", "contacts"):
            folder = vault_dir / "_ref" / "buildtrack" / kind
            if not dry_run:
                folder.mkdir(parents=True, exist_ok=True)

            records = data.get(kind, [])
            counts[kind] = len(records)

            used_names: dict[str, int] = {}
            expected_files: set[str] = set()
            planned: list[tuple[str, str, dict[str, Any]]] = []

            for rec in records:
                base_title = _title_case_filename(_record_display_name(kind, rec))
                key_lower = base_title.lower()
                if key_lower in used_names:
                    rec_id = str(rec.get("id") or used_names[key_lower] + 1)
                    title = f"{base_title} ({rec_id})"
                    used_names[key_lower] += 1
                else:
                    title = base_title
                    used_names[key_lower] = 1
                filename = f"{title}.md"
                expected_files.add(filename)
                planned.append((filename, title, rec))

            for filename, title, rec in planned:
                content = _render_reference_note(kind, title, rec, synced_at)
                if not dry_run:
                    _atomic_write_text(folder / filename, content)
                written += 1

            if folder.is_dir():
                for existing in folder.glob("*.md"):
                    if existing.name.lower() == "_index.md":
                        continue
                    if existing.name not in expected_files:
                        if not dry_run:
                            existing.unlink()
                        removed += 1

        index_script = vault_dir / "_tools" / "index.py"
        if not dry_run and index_script.is_file():
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(index_script),
                    "_ref/buildtrack/jobs",
                    "_ref/buildtrack/projects",
                    "_ref/buildtrack/contacts",
                    "projects",
                ],
                cwd=str(vault_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"_tools/index.py failed: {detail}")

        return {
            "jobs": counts.get("jobs", 0),
            "projects": counts.get("projects", 0),
            "contacts": counts.get("contacts", 0),
            "written": written,
            "removed": removed,
            "dry_run": dry_run,
        }

    def execute_action(
        self,
        action: ProposedAction,
        fm: ThreadFrontmatter,
        vault_dir: Path | None = None,
    ) -> str:
        target_name = _strip_wikilink(action.target)
        resolved = _lookup_bt_target(vault_dir, target_name)
        collection = resolved.collection if resolved else ""
        bt_id = resolved.bt_id if resolved else ""

        action_key = action.action_key or action_dedupe_key(
            fm.thread_id, action.kind, action.target, action.text
        )
        source_ref = (
            fm.last_message_id.strip()
            or canonical_source_ref(fm.last_message_id, fm.thread_id, fm.last_date, fm.from_email)
        )
        source_label = f"Email: {fm.subject or fm.thread_id}"
        date_ymd = fm.last_date[:10] if len(fm.last_date) >= 10 else _utc_now()[:10]

        about_ref = {"collection": collection or "projects", "id": bt_id or target_name}

        tool_name: str
        payload: dict[str, Any]

        if action.kind == "log_note":
            tool_name = "add_note"
            payload = {
                "about": [about_ref],
                "kind": "email",
                "date": date_ymd,
                "body": action.text,
                "source": {"kind": "email", "ref": source_ref, "label": source_label},
                "source_ref": source_ref,
            }
        elif action.kind == "create_task":
            tool_name = "create_task"
            payload = {
                "name": action.text,
                "source_ref": source_ref,
            }
            if collection == "projects" and bt_id:
                payload["projectId"] = bt_id
            elif collection == "jobs" and bt_id:
                payload["jobId"] = bt_id
            elif collection in ("people", "accounts") and bt_id:
                payload["partyId"] = bt_id
            elif target_name:
                payload["target"] = target_name
        elif action.kind == "update_waiting_on":
            tool_name = "update_project"
            low_text = action.text.strip().lower()
            waiting_val: Any
            if low_text in ("none", "clear", ""):
                waiting_val = None
            elif low_text.startswith("us"):
                waiting_val = {"who": "us", "note": action.text}
            else:
                waiting_val = {"who": "party", "note": action.text}
            payload = {
                "projectId": bt_id or target_name,
                "waitingOn": waiting_val,
                "source_ref": source_ref,
            }
        elif action.kind == "flag_change_order":
            tool_name = "add_note"
            payload = {
                "about": [about_ref],
                "kind": "decision",
                "date": date_ymd,
                "body": f"[Change Order Flag] {action.text}",
                "decision": {"status": "proposed"},
                "source": {"kind": "email", "ref": source_ref, "label": source_label},
                "source_ref": source_ref,
            }
        elif action.kind == "link_thread":
            tool_name = "add_note"
            payload = {
                "about": [about_ref],
                "kind": "email",
                "date": date_ymd,
                "body": f"[Linked Thread: {fm.subject or fm.thread_id}] {action.text}",
                "source": {"kind": "email", "ref": source_ref, "label": source_label},
                "source_ref": source_ref,
            }
        else:
            raise ValueError(f"Unsupported action kind: {action.kind!r}")

        cmd_args = [
            "call",
            tool_name,
            "--json",
            json.dumps(payload, ensure_ascii=False),
            "--label",
            self.label,
        ]
        if self.auto_confirm:
            cmd_args.append("--yes")

        code, stdout, stderr = self._run_cli(cmd_args)
        if code != 0:
            detail = (stderr or stdout).strip() or f"exit code {code}"
            raise RuntimeError(f"BuildTrack {tool_name} failed for {action.kind}: {detail}")

        ext_ref = f"bt:{tool_name}:{action_key}"
        text = stdout.strip()
        if text:
            try:
                resp = json.loads(text)
                if isinstance(resp, dict):
                    if isinstance(resp.get("note"), dict) and resp["note"].get("id"):
                        ext_ref = f"bt:notes/{resp['note']['id']}"
                    elif resp.get("external_ref"):
                        ext_ref = str(resp["external_ref"])
                    elif resp.get("id"):
                        ext_ref = f"bt:{tool_name}/{resp['id']}"
            except ValueError:
                pass
        return ext_ref
