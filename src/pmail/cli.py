from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from pmail.buildtrack import BuildTrackAdapter
from pmail.vault import (
    ProviderKind,
    VaultConfig,
    apply_vault,
    build_provider,
    init_vault,
    list_queue,
    load_config,
    mute_threads,
    purge_muted_notes,
    rebuild_index,
    sync_vault,
    vault_status,
)


def _resolve_vault(args: argparse.Namespace) -> Path:
    raw = getattr(args, "vault", None) or os.environ.get("PMAIL_VAULT") or "."
    return Path(raw).expanduser().resolve()


def _emit(data: Any, *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    elif text:
        print(text)


def _add_shared_flags(parser: argparse.ArgumentParser, *, is_root: bool = False) -> None:
    if is_root:
        parser.add_argument(
            "--vault",
            default=None,
            help="Vault directory (default: $PMAIL_VAULT or current directory)",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            help="Output machine-readable JSON",
        )
    else:
        parser.add_argument(
            "--vault",
            default=argparse.SUPPRESS,
            help="Vault directory (default: $PMAIL_VAULT or current directory)",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output machine-readable JSON",
        )


def _cmd_init(args: argparse.Namespace) -> int:
    target_raw = args.dir or getattr(args, "vault", None) or os.environ.get("PMAIL_VAULT") or "."
    target = Path(target_raw).expanduser().resolve()

    provider: ProviderKind = args.provider
    fixture_path = ""
    if args.fixture:
        fixture_path = str(Path(args.fixture).expanduser().resolve())

    config = VaultConfig(
        provider=provider,
        mailbox_email=args.mailbox or "",
        fixture_path=fixture_path,
        buildtrack_cli=args.buildtrack_cli or "",
        lookback_days=args.lookback_days,
        mcp_url=args.mcp_url,
        max_messages=args.max_messages,
    )
    template_dir = Path(args.template).expanduser().resolve() if args.template else None
    result = init_vault(target, template_dir=template_dir, config=config)

    text = (
        f"Initialized vault: {result['vault_dir']}\n"
        f"  created: {len(result['created_files'])} files, skipped: {len(result['skipped_files'])} existing\n"
        f"  config:  {result['config_path']}\n"
        f"  state:   {result['db_path']}\n"
        f"  dropbox: {'ignored' if result['dropbox_ignored'] else 'not ignored'} ({result['dropbox_ignore_note']})"
    )
    _emit(result, as_json=bool(args.json), text=text)
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    config = load_config(vault_dir)
    if args.lookback_days is not None:
        config.lookback_days = args.lookback_days
    if args.mcp_url is not None:
        config.mcp_url = args.mcp_url
    if args.max_messages is not None:
        config.max_messages = args.max_messages
    provider_override = args.provider
    if not provider_override and args.fixture:
        provider_override = "fixture"

    provider = build_provider(
        vault_dir,
        config,
        provider_override=provider_override,
        fixture_override=args.fixture,
    )
    result = sync_vault(vault_dir, provider)
    payload = asdict(result)
    payload["errors"] = list(result.errors)

    lines = [
        f"Sync ({provider.name}): fetched={result.fetched_messages} new={result.new_messages} "
        f"created={result.created_threads} updated={result.updated_threads} "
        f"muted={result.muted_threads} reopened={result.reopened_threads}"
    ]
    for err in result.errors:
        lines.append(f"  error: {err}")
    _emit(payload, as_json=bool(args.json), text="\n".join(lines))
    return 1 if result.errors else 0


def _cmd_sync_bt(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    config = load_config(vault_dir)
    adapter = BuildTrackAdapter(cli_path=config.buildtrack_cli or None)
    result = adapter.mirror_references(
        vault_dir,
        dry_run=bool(args.dry_run),
        fixture_path=args.fixture,
    )
    mode = " (dry-run)" if result["dry_run"] else ""
    text = (
        f"BuildTrack sync{mode}: jobs={result['jobs']} projects={result['projects']} "
        f"contacts={result['contacts']} written={result['written']} removed={result['removed']}"
    )
    _emit(result, as_json=bool(args.json), text=text)
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    config = load_config(vault_dir)
    adapter = BuildTrackAdapter(cli_path=config.buildtrack_cli or None)
    result = apply_vault(vault_dir, bt_adapter=adapter, dry_run=bool(args.dry_run))
    payload = asdict(result)
    payload["errors"] = list(result.errors)
    payload["dry_run"] = bool(args.dry_run)

    mode = " (dry-run)" if args.dry_run else ""
    lines = [
        f"Apply{mode}: processed={result.processed_threads} applied={result.applied_actions} "
        f"skipped={result.skipped_actions} muted={result.muted_threads} triaged={result.triaged_threads}"
    ]
    for err in result.errors:
        lines.append(f"  error: {err}")
    _emit(payload, as_json=bool(args.json), text="\n".join(lines))
    return 1 if result.errors else 0


def _cmd_queue(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    status_filter: str | None = None if args.status == "all" else args.status
    paths = list_queue(vault_dir, status=status_filter)
    if args.json:
        print(json.dumps(paths, indent=2, ensure_ascii=False))
    else:
        for rel in paths:
            print(rel)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    info = vault_status(vault_dir)

    counts = info["status_counts"]
    counts_str = (
        ", ".join(f"{k}={counts[k]}" for k in sorted(counts))
        if counts
        else "none"
    )
    checks = info["checks"]
    text = (
        f"Vault:             {info['vault_dir']}\n"
        f"Provider:          {info['provider']}"
        + (f" ({info['mailbox_email']})" if info["mailbox_email"] else "")
        + "\n"
        f"Last sync:         {info['last_sync_at'] or 'never'}\n"
        f"Last apply:        {info['last_apply_at'] or 'never'}\n"
        f"Threads by status: {counts_str}\n"
        f"Pending approvals: {info['pending_approvals']}\n"
        f"Checks:            01_ingest={checks['01_ingest']} | 03_apply={checks['03_apply']}"
    )
    _emit(info, as_json=bool(args.json), text=text)
    return 0


def _cmd_rebuild(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    result = rebuild_index(vault_dir)
    lines = [f"Rebuilt thread index: {result['threads_indexed']} threads"]
    if result["index_output"]:
        lines.append(result["index_output"])
    _emit(result, as_json=bool(args.json), text="\n".join(lines))
    return 0


def _cmd_mute(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    result = mute_threads(
        vault_dir,
        args.pattern,
        field=args.field,
        effect=args.effect,
    )
    action_word = "Added" if result["rule_added"] else "Existing"
    text = (
        f"{action_word} {result['effect']} rule: {result['field']}={result['pattern']} "
        f"(muted={result['muted_threads']}, removed={result['removed_notes']})"
    )
    _emit(result, as_json=bool(args.json), text=text)
    return 0


def _cmd_purge_muted(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    purged = purge_muted_notes(vault_dir)
    payload = {
        "vault_dir": str(vault_dir),
        "purged_notes": purged,
    }
    _emit(
        payload,
        as_json=bool(args.json),
        text=f"Purged {purged} muted note(s) from mail/ (SQLite history preserved).",
    )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    vault_dir = _resolve_vault(args)
    links_script = vault_dir / "_tools" / "links.py"
    if not links_script.is_file():
        payload = {"passed": False, "error": f"Missing {links_script}"}
        _emit(payload, as_json=bool(args.json), text=f"fail: missing {links_script}")
        return 1

    proc = subprocess.run(
        [sys.executable, "-I", str(links_script), str(vault_dir)],
        cwd=str(vault_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    passed = proc.returncode == 0
    output = (proc.stdout or proc.stderr).strip()
    payload = {
        "passed": passed,
        "vault_dir": str(vault_dir),
        "output": output,
    }
    verdict = "pass" if passed else "fail"
    _emit(payload, as_json=bool(args.json), text=f"{verdict}: {output}")
    return 0 if passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pmail",
        description="Local-first email triage vault CLI for Obsidian and BuildTrack.",
    )
    _add_shared_flags(parser, is_root=True)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a pMail-Vault directory from template")
    _add_shared_flags(p_init)
    p_init.add_argument("dir", nargs="?", default=None, help="Target vault directory")
    p_init.add_argument(
        "--provider",
        choices=("gmail", "imap", "fixture", "google-workspace-mcp"),
        default="fixture",
        help="Mail provider (default: fixture)",
    )
    p_init.add_argument("--mailbox", default="", help="Primary mailbox email address")
    p_init.add_argument("--fixture", default="", help="Path to JSON fixture file")
    p_init.add_argument("--buildtrack-cli", default="", help="Path to buildtrack CLI")
    p_init.add_argument("--lookback-days", type=int, default=14, help="Initial sync lookback days")
    p_init.add_argument(
        "--mcp-url",
        default="http://127.0.0.1:8765/mcp",
        help="Google Workspace MCP server URL",
    )
    p_init.add_argument(
        "--max-messages",
        type=int,
        default=50,
        help="Maximum messages fetched per MCP sync",
    )
    p_init.add_argument("--template", default="", help="Custom template directory")
    p_init.set_defaults(func=_cmd_init)

    p_sync = sub.add_parser("sync", help="Fetch new mail into the vault")
    _add_shared_flags(p_sync)
    p_sync.add_argument(
        "--provider",
        choices=("gmail", "imap", "fixture", "google-workspace-mcp"),
        default=None,
        help="Override configured mail provider",
    )
    p_sync.add_argument("--fixture", default=None, help="Override JSON fixture path")
    p_sync.add_argument("--lookback-days", type=int, default=None, help="Override lookback window")
    p_sync.add_argument("--mcp-url", default=None, help="Override Google Workspace MCP server URL")
    p_sync.add_argument(
        "--max-messages",
        type=int,
        default=None,
        help="Override maximum messages fetched per MCP sync",
    )
    p_sync.set_defaults(func=_cmd_sync)

    p_sync_bt = sub.add_parser("sync-bt", help="Refresh read-only BuildTrack reference notes")
    _add_shared_flags(p_sync_bt)
    p_sync_bt.add_argument("--fixture", default=None, help="Load BuildTrack records from JSON file")
    p_sync_bt.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    p_sync_bt.set_defaults(func=_cmd_sync_bt)

    p_apply = sub.add_parser("apply", help="Execute approved actions and persist mute rules")
    _add_shared_flags(p_apply)
    p_apply.add_argument("--dry-run", action="store_true", help="Simulate actions without mutating")
    p_apply.set_defaults(func=_cmd_apply)

    p_queue = sub.add_parser("queue", help="List mail thread files matching a status")
    _add_shared_flags(p_queue)
    p_queue.add_argument(
        "--status",
        choices=("new", "review", "approve", "triaged", "mute", "muted", "all"),
        default="new",
        help="Thread status filter (default: new)",
    )
    p_queue.set_defaults(func=_cmd_queue)

    p_status = sub.add_parser("status", help="Show vault health and counts")
    _add_shared_flags(p_status)
    p_status.set_defaults(func=_cmd_status)

    p_rebuild = sub.add_parser("rebuild", help="Rebuild SQLite index and folder _index.md files")
    _add_shared_flags(p_rebuild)
    p_rebuild.set_defaults(func=_cmd_rebuild)

    p_mute = sub.add_parser(
        "mute",
        help="Add a mute or keep rule and mute matching existing mail threads",
    )
    _add_shared_flags(p_mute)
    p_mute.add_argument("pattern", help="Sender email, domain, or subject glob pattern")
    p_mute.add_argument(
        "--field",
        choices=("from", "domain", "subject"),
        default="from",
        help="Rule field to match against (default: from)",
    )
    p_mute.add_argument(
        "--effect",
        choices=("mute", "keep"),
        default="mute",
        help="Rule effect: mute or keep allowlist (default: mute)",
    )
    p_mute.set_defaults(func=_cmd_mute)

    p_purge = sub.add_parser(
        "purge-muted",
        help="Remove muted markdown notes from mail/ while preserving SQLite history",
    )
    _add_shared_flags(p_purge)
    p_purge.set_defaults(func=_cmd_purge_muted)

    p_check = sub.add_parser("check", help="Validate vault links and inputs via _tools/links.py")
    _add_shared_flags(p_check)
    p_check.set_defaults(func=_cmd_check)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
