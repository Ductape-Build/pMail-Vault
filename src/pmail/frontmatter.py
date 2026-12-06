from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, NamedTuple, cast

from pmail.domain import (
    ACTION_KINDS,
    THREAD_STATUSES,
    TRIAGE_BUCKETS,
    WAITING_ON_VALUES,
    ActionKind,
    ProposedAction,
    RawMessage,
    ThreadFrontmatter,
    ThreadStatus,
    TriageBucket,
    WaitingOn,
    action_dedupe_key,
)

_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+):(.*)$")
_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_YAML_KEYWORDS = frozenset({"true", "false", "null", "yes", "no", "on", "off", "~"})
_QUOTE_ANYWHERE_CHARS = frozenset(":#[]{}\"'\\\n\r\t,")
_QUOTE_LEADING_CHARS = frozenset("-?*&!|>%@`~")

_CALLOUT_START_RE = re.compile(r"^>\s*\[!important\]\s*Agent Proposal\b", re.IGNORECASE)
_HEADING_PROPOSAL_RE = re.compile(r"^##\s+Agent Proposal\s*$", re.IGNORECASE)
_H2_RE = re.compile(r"^##\s+")
_THREAD_HEADING_RE = re.compile(r"^##\s+Thread\s*$", re.MULTILINE)
_SOURCE_REF_RE = re.compile(r"<!--\s*(msg:[a-fA-F0-9]+)\s*-->")

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$")
_BRACKET_ACTION_RE = re.compile(r"^\[([a-z_]+)\]\s*(.+?)\s*\|\s*(.+)$")
_HUMAN_ACTION_RE = re.compile(
    r"^(log\s+note|create\s+task|update\s+waiting\s+on|set\s+waiting\s+on|flag\s+change\s+order|link\s+thread)"
    r"(?:\s+(?:on|for|in|to|with))?\s+(.+?)\s*:\s*(.+)$",
    re.IGNORECASE,
)

_HUMAN_KIND_MAP: dict[str, ActionKind] = {
    "log note": "log_note",
    "create task": "create_task",
    "update waiting on": "update_waiting_on",
    "set waiting on": "update_waiting_on",
    "flag change order": "flag_change_order",
    "link thread": "link_thread",
}

_FRONTMATTER_FIELDS = (
    "type",
    "thread_id",
    "subject",
    "status",
    "bucket",
    "project",
    "people",
    "from_email",
    "from_name",
    "waiting_on",
    "last_date",
    "last_message_id",
    "message_count",
    "triaged_at",
    "summary",
    "tags",
)


class _FrontmatterSplit(NamedTuple):
    inner: str | None
    closing_and_rest: str
    body: str


def _split_frontmatter(markdown: str) -> _FrontmatterSplit:
    text = markdown.lstrip("\ufeff")
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return _FrontmatterSplit(None, markdown, markdown)

    first_nl = text.index("\n")
    pos = first_nl + 1
    while pos <= len(text):
        next_nl = text.find("\n", pos)
        line_end = len(text) if next_nl == -1 else next_nl
        line = text[pos:line_end].rstrip("\r")
        if line.rstrip() == "---":
            inner = text[first_nl + 1 : pos]
            if inner.endswith("\r\n"):
                inner = inner[:-2]
            elif inner.endswith("\n"):
                inner = inner[:-1]
            closing_and_rest = text[pos:]
            body = "" if next_nl == -1 else text[next_nl + 1 :]
            return _FrontmatterSplit(inner, closing_and_rest, body)
        if next_nl == -1:
            break
        pos = next_nl + 1

    return _FrontmatterSplit(None, markdown, markdown)


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s[0] not in ('"', "'"):
        s = re.split(r"\s+#", s, maxsplit=1)[0].strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except ValueError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    low = s.lower()
    if low in ("null", "~"):
        return ""
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    return s


def _parse_flow_list(raw: str) -> list[str]:
    inner = raw.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1].strip()
    if not inner:
        return []

    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(inner[i])
            elif ch == '"':
                quote = None
        elif quote == "'":
            buf.append(ch)
            if ch == "'" and i + 1 < n and inner[i + 1] == "'":
                i += 1
                buf.append(inner[i])
            elif ch == "'":
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
                buf.append(ch)
            elif ch == ",":
                val = _parse_scalar("".join(buf))
                items.append("" if val is None else str(val))
                buf = []
            else:
                buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        val = _parse_scalar(tail)
        items.append("" if val is None else str(val))
    return items


def parse_yaml_frontmatter(frontmatter_text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    lines = frontmatter_text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        m = _KEY_LINE_RE.match(raw_line)
        if not m:
            i += 1
            continue
        key = m.group(1)
        rest = m.group(2).strip()
        if rest.startswith("[") and rest.endswith("]"):
            data[key] = _parse_flow_list(rest)
            i += 1
        elif not rest:
            block_items: list[str] = []
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                bm = re.match(r"^\s+-\s*(.*)$", nxt)
                if bm:
                    val = _parse_scalar(bm.group(1))
                    block_items.append("" if val is None else str(val))
                    j += 1
                else:
                    break
            data[key] = block_items if block_items else ""
            i = j
        else:
            data[key] = _parse_scalar(rest)
            i += 1
    return data


def _format_yaml_string(value: str) -> str:
    if not value:
        return '""'
    if (
        value != value.strip()
        or any(ch in _QUOTE_ANYWHERE_CHARS for ch in value)
        or value[0] in _QUOTE_LEADING_CHARS
        or value.lower() in _YAML_KEYWORDS
        or _NUMBER_RE.match(value)
    ):
        return json.dumps(value, ensure_ascii=False)
    return value


def _format_yaml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if value is None:
        return '""'
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        rendered_items = [json.dumps(str(item), ensure_ascii=False) for item in value]
        return "[" + ", ".join(rendered_items) + "]"
    return _format_yaml_string(str(value))


def render_yaml_frontmatter(data: dict[str, object]) -> str:
    lines = ["---"]
    for key, value in data.items():
        lines.append(f"{key}: {_format_yaml_value(value)}")
    lines.append("---")
    return "\n".join(lines)


def _as_str_tuple(val: Any) -> tuple[str, ...]:
    if isinstance(val, (list, tuple)):
        return tuple(str(v) for v in val if str(v).strip())
    if isinstance(val, str) and val.strip():
        return (val.strip(),)
    return ()


def _dict_to_frontmatter(raw: dict[str, Any]) -> ThreadFrontmatter:
    raw_status = str(raw.get("status", "new") or "new").strip()
    status: ThreadStatus = (
        cast(ThreadStatus, raw_status) if raw_status in THREAD_STATUSES else "new"
    )
    raw_bucket = str(raw.get("bucket", "") or "").strip()
    bucket: TriageBucket = (
        cast(TriageBucket, raw_bucket) if raw_bucket in TRIAGE_BUCKETS else ""
    )
    raw_waiting = str(raw.get("waiting_on", "") or "").strip()
    waiting_on: WaitingOn = (
        cast(WaitingOn, raw_waiting) if raw_waiting in WAITING_ON_VALUES else ""
    )
    raw_count = raw.get("message_count", 0)
    try:
        message_count = int(raw_count) if raw_count != "" else 0
    except (TypeError, ValueError):
        message_count = 0

    return ThreadFrontmatter(
        type=str(raw.get("type", "email-thread") or "email-thread"),
        thread_id=str(raw.get("thread_id", "") or ""),
        subject=str(raw.get("subject", "") or ""),
        status=status,
        bucket=bucket,
        project=str(raw.get("project", "") or ""),
        people=_as_str_tuple(raw.get("people", ())),
        from_email=str(raw.get("from_email", "") or ""),
        from_name=str(raw.get("from_name", "") or ""),
        waiting_on=waiting_on,
        last_date=str(raw.get("last_date", "") or ""),
        last_message_id=str(raw.get("last_message_id", "") or ""),
        message_count=message_count,
        triaged_at=str(raw.get("triaged_at", "") or ""),
        summary=str(raw.get("summary", "") or ""),
        tags=_as_str_tuple(raw.get("tags", ())),
    )


def _frontmatter_to_dict(fm: ThreadFrontmatter) -> dict[str, object]:
    return {name: getattr(fm, name) for name in _FRONTMATTER_FIELDS}


def _parse_action_line(line: str, thread_id: str) -> ProposedAction | None:
    m = _CHECKBOX_RE.match(line)
    if not m:
        return None
    checked = m.group(1).lower() == "x"
    payload = m.group(2).strip()

    bm = _BRACKET_ACTION_RE.match(payload)
    if bm:
        raw_kind = bm.group(1).strip().lower()
        if raw_kind in ACTION_KINDS:
            kind = cast(ActionKind, raw_kind)
            target = bm.group(2).strip()
            text = bm.group(3).strip()
            return ProposedAction(
                checked=checked,
                kind=kind,
                target=target,
                text=text,
                action_key=action_dedupe_key(thread_id, kind, target, text),
            )

    parts = [p.strip() for p in payload.split("|", 2)]
    if len(parts) == 3:
        raw_kind = parts[0].lower()
        if raw_kind in ACTION_KINDS:
            kind = cast(ActionKind, raw_kind)
            target, text = parts[1], parts[2]
            return ProposedAction(
                checked=checked,
                kind=kind,
                target=target,
                text=text,
                action_key=action_dedupe_key(thread_id, kind, target, text),
            )

    hm = _HUMAN_ACTION_RE.match(payload)
    if hm:
        verb = " ".join(hm.group(1).lower().split())
        kind = _HUMAN_KIND_MAP[verb]
        target = hm.group(2).strip()
        text = hm.group(3).strip()
        return ProposedAction(
            checked=checked,
            kind=kind,
            target=target,
            text=text,
            action_key=action_dedupe_key(thread_id, kind, target, text),
        )

    return None


def _extract_proposal_lines(body: str) -> list[str]:
    lines = body.splitlines()
    collected: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _CALLOUT_START_RE.match(line):
            i += 1
            while i < len(lines) and lines[i].startswith(">"):
                inner = lines[i][1:]
                if inner.startswith(" "):
                    inner = inner[1:]
                collected.append(inner)
                i += 1
            continue
        if _HEADING_PROPOSAL_RE.match(line):
            i += 1
            while i < len(lines) and not _H2_RE.match(lines[i]):
                collected.append(lines[i])
                i += 1
            continue
        i += 1
    return collected


def parse_thread_note(markdown: str) -> tuple[ThreadFrontmatter, list[ProposedAction], str]:
    inner, _, body = _split_frontmatter(markdown)
    raw = parse_yaml_frontmatter(inner) if inner is not None else {}
    fm = _dict_to_frontmatter(raw)

    actions: list[ProposedAction] = []
    for pline in _extract_proposal_lines(body):
        action = _parse_action_line(pline, fm.thread_id)
        if action is not None:
            actions.append(action)

    thread_match = _THREAD_HEADING_RE.search(body)
    if thread_match is not None:
        thread_body = body[thread_match.end() :].lstrip("\r\n")
    else:
        thread_body = body.lstrip("\r\n")

    return fm, actions, thread_body


def _sort_key_newest_first(msg: RawMessage) -> tuple[float, str, str]:
    s = msg.sent_at.strip()
    ts = float("-inf")
    if s:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        except ValueError:
            pass
    return (ts, s, msg.message_id)


def _format_action_line(action: ProposedAction) -> str:
    mark = "x" if action.checked else " "
    return f"- [{mark}] {action.kind} | {action.target} | {action.text}"


def _render_message_block(msg: RawMessage) -> str:
    sender = f"{msg.from_name} <{msg.from_email}>" if msg.from_name else msg.from_email
    content = msg.body_text.strip() or msg.snippet.strip()
    lines = [
        f"<!-- {msg.source_ref} -->",
        f"### {msg.sent_at} — {sender}",
    ]
    if content:
        lines.append("")
        lines.append(content)
    return "\n".join(lines)


def _strip_leading_thread_heading(existing_body: str) -> str:
    stripped = existing_body.lstrip("\r\n")
    m = re.match(r"^##\s+Thread\s*\r?\n+", stripped)
    if m:
        return stripped[m.end() :]
    return stripped


def render_thread_note(
    fm: ThreadFrontmatter,
    proposal_summary: str,
    actions: list[ProposedAction],
    messages: list[RawMessage],
    existing_body: str = "",
) -> str:
    parts: list[str] = [render_yaml_frontmatter(_frontmatter_to_dict(fm)), ""]
    parts.append(f"# {fm.subject or '(no subject)'}")

    summary_clean = proposal_summary.strip()
    if summary_clean or actions:
        callout = ["> [!important] Agent Proposal"]
        if summary_clean:
            for sline in summary_clean.splitlines():
                callout.append(f"> {sline}" if sline.strip() else ">")
        if summary_clean and actions:
            callout.append(">")
        for action in actions:
            callout.append(f"> {_format_action_line(action)}")
        parts.append("")
        parts.append("\n".join(callout))

    clean_existing = _strip_leading_thread_heading(existing_body).strip()
    seen_refs = set(_SOURCE_REF_RE.findall(clean_existing))

    new_messages: list[RawMessage] = []
    for msg in messages:
        if msg.source_ref in seen_refs:
            continue
        seen_refs.add(msg.source_ref)
        new_messages.append(msg)

    new_messages.sort(key=_sort_key_newest_first, reverse=True)

    thread_sections = [_render_message_block(m) for m in new_messages]
    if clean_existing:
        thread_sections.append(clean_existing)

    parts.append("")
    parts.append("## Thread")
    if thread_sections:
        parts.append("")
        parts.append("\n\n".join(thread_sections))

    return "\n".join(parts).rstrip("\n") + "\n"


def update_frontmatter_in_place(markdown: str, updates: dict[str, object]) -> str:
    if not updates:
        return markdown

    inner, closing_and_rest, _ = _split_frontmatter(markdown)
    if inner is None:
        header = render_yaml_frontmatter(updates)
        if not markdown:
            return header + "\n"
        return header + "\n\n" + markdown.lstrip("\n")

    lines = inner.splitlines()
    out_lines: list[str] = []
    applied: set[str] = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _KEY_LINE_RE.match(line)
        if m and m.group(1) in updates:
            key = m.group(1)
            out_lines.append(f"{key}: {_format_yaml_value(updates[key])}")
            applied.add(key)
            j = i + 1
            if not m.group(2).strip():
                while j < len(lines) and lines[j].startswith((" ", "\t")):
                    j += 1
            i = j
        else:
            out_lines.append(line)
            i += 1

    for key, value in updates.items():
        if key not in applied:
            out_lines.append(f"{key}: {_format_yaml_value(value)}")

    new_inner = "\n".join(out_lines)
    prefix = "\ufeff" if markdown.startswith("\ufeff") else ""
    if new_inner:
        return f"{prefix}---\n{new_inner}\n{closing_and_rest}"
    return f"{prefix}---\n{closing_and_rest}"
