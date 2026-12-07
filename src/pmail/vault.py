from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from pmail.buildtrack import BuildTrackAdapter
from pmail.domain import (
    ApplyResult,
    MailRule,
    RawMessage,
    RuleEffect,
    RuleField,
    SyncResult,
    ThreadFrontmatter,
    ThreadStatus,
    action_dedupe_key,
    evaluate_rules,
    match_rule,
    next_status_on_reply,
    thread_filename,
)
from pmail.frontmatter import (
    parse_thread_note,
    parse_yaml_frontmatter,
    render_thread_note,
    update_frontmatter_in_place,
)
from pmail.providers.base import MailProvider, html_to_text, looks_like_html, make_snippet
from pmail.providers.fixture import FixtureProvider
from pmail.providers.gmail import GmailProvider
from pmail.providers.gworkspace_mcp import GoogleWorkspaceMcpProvider
from pmail.providers.imap import ImapProvider
from pmail.rules import append_mute_rule, append_rule, load_mail_rules
from pmail.store import StateStore

ProviderKind = Literal["gmail", "imap", "fixture", "google-workspace-mcp"]

_PROPOSAL_CALLOUT_RE = re.compile(r"^>\s*\[!important\]\s*Agent Proposal\b", re.IGNORECASE)
_CHECKBOX_LINE_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+")
_INDEX_FOLDERS = (
    "_ref/buildtrack/jobs",
    "_ref/buildtrack/projects",
    "_ref/buildtrack/contacts",
    "projects",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class VaultConfig:
    provider: ProviderKind = "fixture"
    mailbox_email: str = ""
    lookback_days: int = 14
    buildtrack_cli: str = ""
    fixture_path: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password_env: str = "PMAIL_IMAP_PASSWORD"
    imap_folder: str = "INBOX"
    imap_use_ssl: bool = True
    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""
    gmail_token_path: str = ".local/gmail-token.json"
    gmail_query: str = ""
    mcp_url: str = "http://127.0.0.1:8765/mcp"
    max_messages: int = 50
    auto_mute_bulk: bool = True
    write_muted_notes: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VaultConfig:
        raw_provider = str(data.get("provider", "fixture") or "fixture").strip().lower()
        provider: ProviderKind = (
            cast(ProviderKind, raw_provider)
            if raw_provider in ("gmail", "imap", "fixture", "google-workspace-mcp")
            else "fixture"
        )
        return cls(
            provider=provider,
            mailbox_email=str(data.get("mailbox_email", "") or ""),
            lookback_days=int(data.get("lookback_days", 14) or 14),
            buildtrack_cli=str(data.get("buildtrack_cli", "") or ""),
            fixture_path=str(data.get("fixture_path", "") or ""),
            imap_host=str(data.get("imap_host", "") or ""),
            imap_port=int(data.get("imap_port", 993) or 993),
            imap_username=str(data.get("imap_username", "") or ""),
            imap_password_env=str(data.get("imap_password_env", "PMAIL_IMAP_PASSWORD") or "PMAIL_IMAP_PASSWORD"),
            imap_folder=str(data.get("imap_folder", "INBOX") or "INBOX"),
            imap_use_ssl=bool(data.get("imap_use_ssl", True)),
            gmail_client_id=str(data.get("gmail_client_id", "") or ""),
            gmail_client_secret=str(data.get("gmail_client_secret", "") or ""),
            gmail_refresh_token=str(data.get("gmail_refresh_token", "") or ""),
            gmail_token_path=str(data.get("gmail_token_path", ".local/gmail-token.json") or ".local/gmail-token.json"),
            gmail_query=str(data.get("gmail_query", "") or ""),
            mcp_url=str(data.get("mcp_url", "http://127.0.0.1:8765/mcp") or "http://127.0.0.1:8765/mcp"),
            max_messages=int(data.get("max_messages", 50) or 50),
            auto_mute_bulk=bool(data.get("auto_mute_bulk", True)),
            write_muted_notes=bool(data.get("write_muted_notes", False)),
        )


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class VaultLock:
    def __init__(self, vault_dir: Path, non_blocking: bool = False) -> None:
        self.lock_path = Path(vault_dir) / ".local" / "run.lock"
        self.non_blocking = non_blocking
        self._fd: int | None = None

    def __enter__(self) -> VaultLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if self.non_blocking else 0)
        try:
            fcntl.flock(fd, flags)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def load_config(vault_dir: Path) -> VaultConfig:
    cfg_path = Path(vault_dir) / ".local" / "config.json"
    if not cfg_path.is_file():
        return VaultConfig()
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return VaultConfig()
    return VaultConfig.from_dict(raw)


def save_config(vault_dir: Path, config: VaultConfig) -> Path:
    cfg_path = Path(vault_dir) / ".local" / "config.json"
    atomic_write_text(cfg_path, json.dumps(config.to_dict(), indent=2, ensure_ascii=False) + "\n")
    return cfg_path


def build_provider(
    vault_dir: Path,
    config: VaultConfig,
    *,
    provider_override: str | None = None,
    fixture_override: str | None = None,
) -> MailProvider:
    kind = (provider_override or config.provider or "fixture").strip().lower()
    if kind == "fixture":
        raw_path = fixture_override or config.fixture_path
        if not raw_path:
            raise ValueError("Fixture provider requires --fixture or fixture_path in .local/config.json.")
        p = Path(raw_path)
        if not p.is_absolute():
            candidate = Path(vault_dir) / p
            if candidate.is_file():
                p = candidate
        return FixtureProvider(p)
    if kind == "imap":
        return ImapProvider(
            host=config.imap_host,
            username=config.imap_username or config.mailbox_email,
            password_env=config.imap_password_env,
            port=config.imap_port,
            folder=config.imap_folder,
            use_ssl=config.imap_use_ssl,
        )
    if kind == "gmail":
        token_path: Path | None = None
        if config.gmail_token_path:
            tp = Path(config.gmail_token_path)
            token_path = tp if tp.is_absolute() else Path(vault_dir) / tp
        return GmailProvider(
            client_id=config.gmail_client_id,
            client_secret=config.gmail_client_secret,
            refresh_token=config.gmail_refresh_token,
            token_path=token_path,
            query=config.gmail_query,
        )
    if kind == "google-workspace-mcp":
        return GoogleWorkspaceMcpProvider(
            user_google_email=config.mailbox_email,
            mcp_url=config.mcp_url,
            query=config.gmail_query,
            max_messages=config.max_messages,
        )
    raise ValueError(f"Unknown mail provider: {kind!r}")


def write_check_md(path: Path, passed: bool, summary: str) -> None:
    clean_summary = summary.strip()
    if passed:
        body = "pass\n"
        if clean_summary:
            body += f"\n{clean_summary}\n"
    else:
        lines = clean_summary.splitlines() if clean_summary else ["unknown error"]
        first = lines[0].strip() or "unknown error"
        rest = "\n".join(lines[1:]).strip()
        body = f"fail: {first}\n"
        if rest:
            body += f"\n{rest}\n"
    atomic_write_text(path, body)


def _set_dropbox_ignore(local_dir: Path) -> tuple[bool, str]:
    try:
        if sys.platform == "darwin":
            if shutil.which("xattr"):
                proc = subprocess.run(
                    ["xattr", "-w", "com.dropbox.ignored", "1", str(local_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return True, "set via xattr"
                return False, f"skipped (xattr failed: {(proc.stderr or proc.stdout).strip()})"
            return False, "skipped (xattr not found)"

        if sys.platform.startswith("linux"):
            if shutil.which("attr"):
                proc = subprocess.run(
                    ["attr", "-s", "com.dropbox.ignored", "-V", "1", str(local_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return True, "set via attr"
                err = (proc.stderr or proc.stdout).strip()
            else:
                err = "attr not installed"
            if hasattr(os, "setxattr"):
                try:
                    os.setxattr(str(local_dir), "user.com.dropbox.ignored", b"1")
                    return True, "set via os.setxattr"
                except OSError as exc:
                    return False, f"skipped ({err}; setxattr: {exc})"
            return False, f"skipped ({err})"

        return False, f"skipped (unsupported platform {sys.platform})"
    except OSError as exc:
        return False, f"skipped ({exc})"


def default_template_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "template"


_PROTECTED_OBSIDIAN_SETTINGS = frozenset(
    {
        ".obsidian/workspace.json",
        ".obsidian/workspace-mobile.json",
        ".obsidian/app.json",
        ".obsidian/appearance.json",
        ".obsidian/core-plugins.json",
        ".obsidian/core-plugins-migration.json",
        ".obsidian/hotkeys.json",
        ".obsidian/graph.json",
        ".obsidian/community-plugins.json",
    }
)


def _is_pmail_plugin_asset(rel: Path) -> bool:
    return (
        len(rel.parts) >= 4
        and rel.parts[:3] == (".obsidian", "plugins", "pmail-inbox")
        and rel.name != "data.json"
    )


def _is_protected_user_path(rel: Path) -> bool:
    posix = rel.as_posix()
    if posix == "_shared/mail-rules.md":
        return True
    if posix in _PROTECTED_OBSIDIAN_SETTINGS:
        return True
    if rel.parts and rel.parts[0] in {"mail", "projects", ".local"}:
        return True
    if rel.parts[:2] == (".obsidian", "plugins") and rel.name == "data.json":
        return True
    return False


def init_vault(
    target_dir: Path,
    template_dir: Path | None = None,
    config: VaultConfig | None = None,
) -> dict[str, Any]:
    target = Path(target_dir).resolve()
    tmpl = Path(template_dir).resolve() if template_dir is not None else default_template_dir()
    if not tmpl.is_dir():
        raise FileNotFoundError(f"Template directory does not exist: {tmpl}")

    target.mkdir(parents=True, exist_ok=True)

    created_files: list[str] = []
    skipped_files: list[str] = []

    for root, dirs, files in os.walk(tmpl):
        rel_root = Path(root).relative_to(tmpl)
        dst_root = target / rel_root
        dst_root.mkdir(parents=True, exist_ok=True)
        for d in dirs:
            (dst_root / d).mkdir(parents=True, exist_ok=True)
        for fname in files:
            src_file = Path(root) / fname
            rel_file = rel_root / fname
            dst_file = target / rel_file
            if dst_file.exists():
                if _is_pmail_plugin_asset(rel_file) and dst_file.is_file():
                    if dst_file.read_bytes() == src_file.read_bytes():
                        skipped_files.append(rel_file.as_posix())
                        continue
                    shutil.copy2(src_file, dst_file)
                    created_files.append(rel_file.as_posix())
                    continue
                if _is_protected_user_path(rel_file) or dst_file.is_file():
                    skipped_files.append(rel_file.as_posix())
                    continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            created_files.append(rel_file.as_posix())

    local_dir = target / ".local"
    (local_dir / "logs").mkdir(parents=True, exist_ok=True)

    db_path = local_dir / "state.sqlite"
    with StateStore(db_path):
        pass

    config_path = local_dir / "config.json"
    if not config_path.exists():
        save_config(target, config or VaultConfig())
        created_files.append(".local/config.json")
    else:
        skipped_files.append(".local/config.json")

    dropbox_ignored, dropbox_ignore_note = _set_dropbox_ignore(local_dir)

    return {
        "vault_dir": str(target),
        "created_files": sorted(created_files),
        "skipped_files": sorted(skipped_files),
        "config_path": str(config_path),
        "db_path": str(db_path),
        "dropbox_ignored": dropbox_ignored,
        "dropbox_ignore_note": dropbox_ignore_note,
    }


def _extract_existing_proposal_summary(markdown: str) -> str:
    lines = markdown.splitlines()
    summary_lines: list[str] = []
    i = 0
    while i < len(lines):
        if _PROPOSAL_CALLOUT_RE.match(lines[i]):
            i += 1
            while i < len(lines) and lines[i].startswith(">"):
                inner = lines[i][1:]
                if inner.startswith(" "):
                    inner = inner[1:]
                if not _CHECKBOX_LINE_RE.match(inner) and not inner.strip().startswith("<!--"):
                    summary_lines.append(inner)
                i += 1
            break
        i += 1
    return "\n".join(summary_lines).strip()


def _extract_extra_frontmatter(markdown: str) -> dict[str, Any]:
    text = markdown.lstrip("\ufeff")
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    parsed = parse_yaml_frontmatter(text[4:end])
    return {k: parsed[k] for k in ("source_ref", "job", "gmail_url", "synced_at") if k in parsed}


def _normalize_message_body(msg: RawMessage) -> RawMessage:
    if not looks_like_html(msg.body_text):
        return msg
    clean_body = html_to_text(msg.body_text)
    snippet = msg.snippet or make_snippet(clean_body)
    return RawMessage(
        message_id=msg.message_id,
        thread_id=msg.thread_id,
        sent_at=msg.sent_at,
        from_email=msg.from_email,
        from_name=msg.from_name,
        subject=msg.subject,
        to_addrs=msg.to_addrs,
        cc_addrs=msg.cc_addrs,
        snippet=snippet,
        body_text=clean_body,
        labels=msg.labels,
        source_ref=msg.source_ref,
        is_bulk=msg.is_bulk,
        list_unsubscribe=msg.list_unsubscribe,
    )


def _message_sort_key(msg: RawMessage) -> tuple[str, str]:
    return (msg.sent_at or "", msg.message_id)


def sync_vault(vault_dir: Path, provider: MailProvider) -> SyncResult:
    vault = Path(vault_dir)
    check_path = vault / "stages" / "01_ingest" / "output" / "check.md"
    now_iso = _utc_now()

    with VaultLock(vault):
        (vault / "mail").mkdir(parents=True, exist_ok=True)
        config = load_config(vault)
        rules = load_mail_rules(vault / "_shared" / "mail-rules.md")

        with StateStore.for_vault(vault) as store:
            cursor_key = f"cursor:{provider.name}"
            cursor = store.get_sync_value(cursor_key)
            try:
                raw_messages, next_cursor = provider.fetch_new(cursor, config.lookback_days)
            except Exception as exc:
                err = f"provider {provider.name} failed: {exc}"
                write_check_md(check_path, False, err)
                return SyncResult(errors=(err,))

            fetched_messages = len(raw_messages)
            new_messages = 0
            created_threads = 0
            updated_threads = 0
            muted_threads = 0
            reopened_threads = 0
            errors: list[str] = []

            grouped: dict[str, list[RawMessage]] = {}
            for raw_msg in raw_messages:
                msg = _normalize_message_body(raw_msg)
                if store.record_message(msg):
                    new_messages += 1
                    grouped.setdefault(msg.thread_id, []).append(msg)

            url_fn = getattr(provider, "thread_url", None)

            for thread_id, msgs in grouped.items():
                try:
                    msgs.sort(key=_message_sort_key)
                    latest = msgs[-1]

                    existing_row = store.get_thread(thread_id)
                    existing_relpath = (existing_row.get("file_relpath") or "") if existing_row else ""
                    if existing_relpath and not existing_relpath.startswith(".muted/"):
                        file_relpath = existing_relpath
                        note_path = vault / file_relpath
                    else:
                        fname = thread_filename(latest.sent_at, latest.subject, thread_id)
                        file_relpath = f"mail/{fname}"
                        note_path = vault / file_relpath

                    existed = note_path.is_file()
                    muted_in_store_only = (
                        not existed
                        and existing_row is not None
                        and existing_row.get("status") == "muted"
                    )

                    has_keep = False
                    has_mute_rule = False
                    rule_project = ""
                    for candidate in reversed(msgs):
                        matched = match_rule(candidate, rules)
                        if matched is not None:
                            if matched.effect == "keep":
                                has_keep = True
                            elif matched.effect == "mute":
                                has_mute_rule = True
                        _, candidate_project = evaluate_rules(
                            candidate,
                            rules,
                            auto_mute_bulk=config.auto_mute_bulk,
                        )
                        if candidate_project and not rule_project:
                            rule_project = candidate_project

                    is_bulk_thread = any(m.is_bulk for m in msgs)
                    should_mute_new = (not has_keep) and (
                        has_mute_rule or (config.auto_mute_bulk and is_bulk_thread)
                    )
                    should_mute_existing = (not has_keep) and has_mute_rule

                    if muted_in_store_only:
                        assert existing_row is not None
                        muted_relpath = existing_relpath or f".muted/{thread_id}"
                        store.upsert_thread(
                            thread_id=thread_id,
                            file_relpath=muted_relpath,
                            subject=existing_row.get("subject") or latest.subject,
                            from_email=latest.from_email or existing_row.get("from_email", ""),
                            from_name=latest.from_name or existing_row.get("from_name", ""),
                            last_message_id=latest.message_id or existing_row.get("last_message_id", ""),
                            last_date=latest.sent_at or existing_row.get("last_date", ""),
                            status="muted",
                            bucket=cast(Any, existing_row.get("bucket", "")),
                            project=existing_row.get("project") or rule_project,
                            triaged_at=existing_row.get("triaged_at", ""),
                            updated_at=now_iso,
                        )
                        updated_threads += 1
                        continue

                    if existed:
                        existing_md = note_path.read_text(encoding="utf-8")
                        existing_fm, existing_actions, existing_body = parse_thread_note(existing_md)
                        existing_proposal_summary = _extract_existing_proposal_summary(existing_md)
                        extra_fm = _extract_extra_frontmatter(existing_md)
                    else:
                        existing_fm = ThreadFrontmatter(thread_id=thread_id)
                        existing_actions = []
                        existing_body = ""
                        existing_proposal_summary = ""
                        extra_fm = {}

                    status: ThreadStatus = existing_fm.status if existed else "new"
                    project = existing_fm.project if existed else ""

                    if not existed:
                        if should_mute_new:
                            status = "muted"
                            muted_threads += 1
                        else:
                            status = "new"
                    else:
                        prior_triaged_at = (
                            existing_fm.triaged_at
                            or (existing_row.get("triaged_at", "") if existing_row else "")
                        )
                        next_st = next_status_on_reply(status, prior_triaged_at, latest.sent_at)
                        if status == "triaged" and next_st == "new":
                            if should_mute_existing:
                                status = "muted"
                                muted_threads += 1
                            else:
                                status = "new"
                                reopened_threads += 1
                        elif status == "new" and should_mute_existing:
                            status = "muted"
                            muted_threads += 1

                    if rule_project and not project:
                        project = rule_project

                    if not existed and status == "muted" and not config.write_muted_notes:
                        muted_relpath = f".muted/{thread_id}"
                        store.upsert_thread(
                            thread_id=thread_id,
                            file_relpath=muted_relpath,
                            subject=latest.subject,
                            from_email=latest.from_email,
                            from_name=latest.from_name,
                            last_message_id=latest.message_id,
                            last_date=latest.sent_at,
                            status="muted",
                            bucket="",
                            project=project,
                            triaged_at="",
                            updated_at=now_iso,
                        )
                        created_threads += 1
                        continue

                    subject = existing_fm.subject or latest.subject
                    message_count = (existing_fm.message_count if existed else 0) + len(msgs)

                    new_fm = ThreadFrontmatter(
                        type=existing_fm.type or "email-thread",
                        thread_id=thread_id,
                        subject=subject,
                        status=status,
                        bucket=existing_fm.bucket if existed else "",
                        project=project,
                        people=existing_fm.people if existed else (),
                        from_email=latest.from_email or existing_fm.from_email,
                        from_name=latest.from_name or existing_fm.from_name,
                        waiting_on=existing_fm.waiting_on if existed else "",
                        last_date=latest.sent_at or existing_fm.last_date,
                        last_message_id=latest.message_id or existing_fm.last_message_id,
                        message_count=message_count,
                        triaged_at=existing_fm.triaged_at if existed else "",
                        summary=existing_fm.summary if existed else "",
                        tags=existing_fm.tags if existed else (),
                    )

                    rendered = render_thread_note(
                        new_fm,
                        existing_proposal_summary,
                        existing_actions,
                        msgs,
                        existing_body=existing_body,
                    )

                    gmail_url = str(extra_fm.get("gmail_url") or "")
                    if not gmail_url and callable(url_fn):
                        gmail_url = str(url_fn(thread_id, latest.message_id) or "")

                    extra_updates: dict[str, object] = {
                        "source_ref": latest.source_ref,
                        "synced_at": now_iso,
                    }
                    if extra_fm.get("job"):
                        extra_updates["job"] = extra_fm["job"]
                    if gmail_url:
                        extra_updates["gmail_url"] = gmail_url
                    rendered = update_frontmatter_in_place(rendered, extra_updates)

                    atomic_write_text(note_path, rendered)

                    store.upsert_thread(
                        thread_id=thread_id,
                        file_relpath=file_relpath,
                        subject=new_fm.subject,
                        from_email=new_fm.from_email,
                        from_name=new_fm.from_name,
                        last_message_id=new_fm.last_message_id,
                        last_date=new_fm.last_date,
                        status=new_fm.status,
                        bucket=new_fm.bucket,
                        project=new_fm.project,
                        triaged_at=new_fm.triaged_at,
                        updated_at=now_iso,
                    )

                    if existed:
                        updated_threads += 1
                    else:
                        created_threads += 1
                except Exception as exc:
                    errors.append(f"thread {thread_id}: {exc}")

            if next_cursor is not None and not errors:
                store.set_sync_value(cursor_key, next_cursor)
            store.set_sync_value("last_sync_at", now_iso)
            store.set_sync_value("last_sync_provider", provider.name)

            summary = (
                f"synced_at: {now_iso}\n"
                f"provider: {provider.name}\n"
                f"fetched_messages: {fetched_messages}\n"
                f"new_messages: {new_messages}\n"
                f"created_threads: {created_threads}\n"
                f"updated_threads: {updated_threads}\n"
                f"muted_threads: {muted_threads}\n"
                f"reopened_threads: {reopened_threads}"
            )
            if errors:
                write_check_md(check_path, False, "; ".join(errors) + "\n" + summary)
            else:
                write_check_md(check_path, True, summary)

            return SyncResult(
                fetched_messages=fetched_messages,
                new_messages=new_messages,
                created_threads=created_threads,
                updated_threads=updated_threads,
                muted_threads=muted_threads,
                reopened_threads=reopened_threads,
                errors=tuple(errors),
            )


def apply_vault(
    vault_dir: Path,
    bt_adapter: BuildTrackAdapter | None = None,
    dry_run: bool = False,
) -> ApplyResult:
    vault = Path(vault_dir)
    mail_dir = vault / "mail"
    rules_path = vault / "_shared" / "mail-rules.md"
    check_path = vault / "stages" / "03_apply" / "output" / "check.md"
    now_iso = _utc_now()

    with VaultLock(vault):
        config = load_config(vault)
        adapter = bt_adapter or BuildTrackAdapter(cli_path=config.buildtrack_cli or None)

        processed_threads = 0
        applied_actions = 0
        skipped_actions = 0
        muted_threads = 0
        triaged_threads = 0
        errors: list[str] = []

        with StateStore.for_vault(vault) as store:
            note_files = (
                sorted(p for p in mail_dir.glob("*.md") if p.name.lower() != "_index.md")
                if mail_dir.is_dir()
                else []
            )

            for note_path in note_files:
                content = note_path.read_text(encoding="utf-8")
                fm, actions, _ = parse_thread_note(content)
                thread_id = fm.thread_id or note_path.stem
                file_relpath = note_path.relative_to(vault).as_posix()
                existing_row = store.get_thread(thread_id)

                if fm.status == "mute":
                    processed_threads += 1
                    try:
                        if not dry_run:
                            if fm.from_email:
                                append_mute_rule(rules_path, fm.from_email)
                            updated_md = update_frontmatter_in_place(
                                content,
                                {"status": "muted", "synced_at": now_iso},
                            )
                            atomic_write_text(note_path, updated_md)
                            if existing_row is None:
                                store.upsert_thread(
                                    thread_id=thread_id,
                                    file_relpath=file_relpath,
                                    subject=fm.subject,
                                    from_email=fm.from_email,
                                    from_name=fm.from_name,
                                    last_message_id=fm.last_message_id,
                                    last_date=fm.last_date,
                                    status="muted",
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    triaged_at=fm.triaged_at,
                                    updated_at=now_iso,
                                )
                            else:
                                store.update_thread_status(
                                    thread_id,
                                    "muted",
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    updated_at=now_iso,
                                )
                        muted_threads += 1
                    except Exception as exc:
                        errors.append(f"{file_relpath}: {exc}")

                elif fm.status == "triaged":
                    already_recorded = (
                        existing_row is not None
                        and existing_row.get("status") == "triaged"
                        and bool(existing_row.get("triaged_at"))
                    )
                    if not already_recorded:
                        processed_threads += 1
                        ts = fm.triaged_at or now_iso
                        if not dry_run:
                            if not fm.triaged_at:
                                updated_md = update_frontmatter_in_place(
                                    content,
                                    {"triaged_at": ts},
                                )
                                atomic_write_text(note_path, updated_md)
                            if existing_row is None:
                                store.upsert_thread(
                                    thread_id=thread_id,
                                    file_relpath=file_relpath,
                                    subject=fm.subject,
                                    from_email=fm.from_email,
                                    from_name=fm.from_name,
                                    last_message_id=fm.last_message_id,
                                    last_date=fm.last_date,
                                    status="triaged",
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    triaged_at=ts,
                                    updated_at=now_iso,
                                )
                            else:
                                store.update_thread_status(
                                    thread_id,
                                    "triaged",
                                    triaged_at=ts,
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    updated_at=now_iso,
                                )
                        triaged_threads += 1

                elif fm.status == "approve":
                    processed_threads += 1
                    checked_actions = [a for a in actions if a.checked]
                    thread_failed = False

                    for action in checked_actions:
                        action_key = action.action_key or action_dedupe_key(
                            thread_id, action.kind, action.target, action.text
                        )
                        if store.has_applied_action(action_key):
                            skipped_actions += 1
                            continue
                        if dry_run:
                            applied_actions += 1
                            continue
                        try:
                            ext_ref = adapter.execute_action(action, fm, vault_dir=vault)
                            store.record_applied_action(
                                action_key=action_key,
                                thread_id=thread_id,
                                kind=action.kind,
                                target=action.target,
                                payload={
                                    "text": action.text,
                                    "subject": fm.subject,
                                    "file": file_relpath,
                                },
                                external_ref=ext_ref,
                                applied_at=now_iso,
                            )
                            applied_actions += 1
                        except Exception as exc:
                            errors.append(f"{file_relpath} ({action.kind}): {exc}")
                            thread_failed = True
                            break

                    if not thread_failed:
                        if not dry_run:
                            updated_md = update_frontmatter_in_place(
                                content,
                                {
                                    "status": "triaged",
                                    "triaged_at": now_iso,
                                    "synced_at": now_iso,
                                },
                            )
                            atomic_write_text(note_path, updated_md)
                            if existing_row is None:
                                store.upsert_thread(
                                    thread_id=thread_id,
                                    file_relpath=file_relpath,
                                    subject=fm.subject,
                                    from_email=fm.from_email,
                                    from_name=fm.from_name,
                                    last_message_id=fm.last_message_id,
                                    last_date=fm.last_date,
                                    status="triaged",
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    triaged_at=now_iso,
                                    updated_at=now_iso,
                                )
                            else:
                                store.update_thread_status(
                                    thread_id,
                                    "triaged",
                                    triaged_at=now_iso,
                                    bucket=fm.bucket,
                                    project=fm.project,
                                    updated_at=now_iso,
                                )
                        triaged_threads += 1

            summary = (
                f"applied_at: {now_iso}\n"
                f"dry_run: {str(dry_run).lower()}\n"
                f"processed_threads: {processed_threads}\n"
                f"applied_actions: {applied_actions}\n"
                f"skipped_actions: {skipped_actions}\n"
                f"muted_threads: {muted_threads}\n"
                f"triaged_threads: {triaged_threads}"
            )
            if not dry_run:
                store.set_sync_value("last_apply_at", now_iso)
                if errors:
                    write_check_md(check_path, False, "; ".join(errors) + "\n" + summary)
                else:
                    write_check_md(check_path, True, summary)

            return ApplyResult(
                processed_threads=processed_threads,
                applied_actions=applied_actions,
                skipped_actions=skipped_actions,
                muted_threads=muted_threads,
                triaged_threads=triaged_threads,
                errors=tuple(errors),
            )


def rebuild_index(vault_dir: Path) -> dict[str, Any]:
    vault = Path(vault_dir)
    mail_dir = vault / "mail"

    with VaultLock(vault):
        entries: list[dict[str, Any]] = []
        if mail_dir.is_dir():
            for note_path in sorted(mail_dir.glob("*.md")):
                if note_path.name.lower() == "_index.md":
                    continue
                fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
                thread_id = fm.thread_id or note_path.stem
                entries.append(
                    {
                        "thread_id": thread_id,
                        "file_relpath": note_path.relative_to(vault).as_posix(),
                        "subject": fm.subject,
                        "from_email": fm.from_email,
                        "from_name": fm.from_name,
                        "last_message_id": fm.last_message_id,
                        "last_date": fm.last_date,
                        "status": fm.status,
                        "bucket": fm.bucket,
                        "project": fm.project,
                        "triaged_at": fm.triaged_at,
                    }
                )

        with StateStore.for_vault(vault) as store:
            indexed = store.rebuild_thread_index(entries)

        index_output = ""
        index_script = vault / "_tools" / "index.py"
        if index_script.is_file():
            proc = subprocess.run(
                [sys.executable, "-I", str(index_script), *_INDEX_FOLDERS],
                cwd=str(vault),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"_tools/index.py failed: {detail}")
            index_output = proc.stdout.strip()

        return {
            "threads_indexed": indexed,
            "index_output": index_output,
        }


def list_queue(vault_dir: Path, status: str | None = "new") -> list[str]:
    vault = Path(vault_dir)
    mail_dir = vault / "mail"
    if not mail_dir.is_dir():
        return []

    matches: list[tuple[str, str]] = []
    for note_path in sorted(mail_dir.glob("*.md")):
        if note_path.name.lower() == "_index.md":
            continue
        fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
        if status is None or fm.status == status:
            rel = note_path.relative_to(vault).as_posix()
            matches.append((fm.last_date or "", rel))

    matches.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    return [rel for _, rel in matches]


def _read_check_verdict(check_path: Path) -> str:
    if not check_path.is_file():
        return "not run"
    first_line = check_path.read_text(encoding="utf-8").splitlines()
    return first_line[0].strip() if first_line else "empty"


def vault_status(vault_dir: Path) -> dict[str, Any]:
    vault = Path(vault_dir).resolve()
    config = load_config(vault)
    mail_dir = vault / "mail"

    counts: dict[str, int] = {}
    if mail_dir.is_dir():
        for note_path in sorted(mail_dir.glob("*.md")):
            if note_path.name.lower() == "_index.md":
                continue
            fm, _, _ = parse_thread_note(note_path.read_text(encoding="utf-8"))
            counts[fm.status] = counts.get(fm.status, 0) + 1

    last_sync_at = ""
    last_apply_at = ""
    db_path = vault / ".local" / "state.sqlite"
    if db_path.is_file():
        with StateStore(db_path) as store:
            last_sync_at = store.get_sync_value("last_sync_at", "") or ""
            last_apply_at = store.get_sync_value("last_apply_at", "") or ""

    checks = {
        "01_ingest": _read_check_verdict(vault / "stages" / "01_ingest" / "output" / "check.md"),
        "03_apply": _read_check_verdict(vault / "stages" / "03_apply" / "output" / "check.md"),
    }

    return {
        "vault_dir": str(vault),
        "provider": config.provider,
        "mailbox_email": config.mailbox_email,
        "last_sync_at": last_sync_at,
        "last_apply_at": last_apply_at,
        "status_counts": counts,
        "pending_approvals": counts.get("approve", 0),
        "checks": checks,
    }


def purge_muted_notes(vault_dir: Path) -> int:
    vault = Path(vault_dir)
    mail_dir = vault / "mail"
    now_iso = _utc_now()
    purged = 0

    with VaultLock(vault):
        if not mail_dir.is_dir():
            return 0
        with StateStore.for_vault(vault) as store:
            for note_path in sorted(mail_dir.glob("*.md")):
                if note_path.name.lower() == "_index.md":
                    continue
                content = note_path.read_text(encoding="utf-8")
                fm, _, _ = parse_thread_note(content)
                if fm.status != "muted":
                    continue
                thread_id = fm.thread_id or note_path.stem
                muted_relpath = f".muted/{thread_id}"
                existing_row = store.get_thread(thread_id)
                if existing_row is None:
                    store.upsert_thread(
                        thread_id=thread_id,
                        file_relpath=muted_relpath,
                        subject=fm.subject,
                        from_email=fm.from_email,
                        from_name=fm.from_name,
                        last_message_id=fm.last_message_id,
                        last_date=fm.last_date,
                        status="muted",
                        bucket=fm.bucket,
                        project=fm.project,
                        triaged_at=fm.triaged_at,
                        updated_at=now_iso,
                    )
                else:
                    store.update_thread_status(
                        thread_id,
                        "muted",
                        file_relpath=muted_relpath,
                        bucket=fm.bucket,
                        project=fm.project,
                        updated_at=now_iso,
                    )
                note_path.unlink()
                purged += 1

    return purged


def mute_threads(
    vault_dir: Path,
    pattern: str,
    *,
    field: RuleField = "from",
    effect: Literal["mute", "keep"] = "mute",
) -> dict[str, Any]:
    vault = Path(vault_dir)
    mail_dir = vault / "mail"
    rules_path = vault / "_shared" / "mail-rules.md"
    now_iso = _utc_now()

    with VaultLock(vault):
        config = load_config(vault)
        rule_added = append_rule(rules_path, field, pattern, effect)

        muted_threads = 0
        removed_notes = 0
        if effect == "mute" and mail_dir.is_dir():
            rule = MailRule(field=field, pattern=pattern, effect="mute")
            with StateStore.for_vault(vault) as store:
                for note_path in sorted(mail_dir.glob("*.md")):
                    if note_path.name.lower() == "_index.md":
                        continue
                    content = note_path.read_text(encoding="utf-8")
                    fm, _, _ = parse_thread_note(content)
                    thread_id = fm.thread_id or note_path.stem
                    probe = RawMessage(
                        message_id=fm.last_message_id or f"probe-{thread_id}",
                        thread_id=thread_id,
                        sent_at=fm.last_date,
                        from_email=fm.from_email,
                        from_name=fm.from_name,
                        subject=fm.subject,
                    )
                    if match_rule(probe, [rule]) is None:
                        continue

                    existing_row = store.get_thread(thread_id)
                    file_relpath = note_path.relative_to(vault).as_posix()
                    if config.write_muted_notes:
                        updated_md = update_frontmatter_in_place(
                            content,
                            {"status": "muted", "synced_at": now_iso},
                        )
                        atomic_write_text(note_path, updated_md)
                        target_relpath = file_relpath
                    else:
                        target_relpath = f".muted/{thread_id}"

                    if existing_row is None:
                        store.upsert_thread(
                            thread_id=thread_id,
                            file_relpath=target_relpath,
                            subject=fm.subject,
                            from_email=fm.from_email,
                            from_name=fm.from_name,
                            last_message_id=fm.last_message_id,
                            last_date=fm.last_date,
                            status="muted",
                            bucket=fm.bucket,
                            project=fm.project,
                            triaged_at=fm.triaged_at,
                            updated_at=now_iso,
                        )
                    else:
                        store.update_thread_status(
                            thread_id,
                            "muted",
                            file_relpath=target_relpath,
                            bucket=fm.bucket,
                            project=fm.project,
                            updated_at=now_iso,
                        )

                    if not config.write_muted_notes:
                        note_path.unlink()
                        removed_notes += 1

                    muted_threads += 1

    return {
        "vault_dir": str(vault.resolve()),
        "field": field,
        "pattern": pattern,
        "effect": effect,
        "rule_added": rule_added,
        "muted_threads": muted_threads,
        "removed_notes": removed_notes,
    }
