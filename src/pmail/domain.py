from __future__ import annotations

import fnmatch
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

ThreadStatus = Literal["new", "review", "approve", "triaged", "mute", "muted"]
TriageBucket = Literal["", "decision", "action", "fyi", "unmatched"]
WaitingOn = Literal["", "us", "party", "none"]
ActionKind = Literal[
    "log_note",
    "create_task",
    "update_waiting_on",
    "flag_change_order",
    "link_thread",
]
RuleField = Literal["from", "domain", "subject"]
RuleEffect = Literal["mute", "project", "keep"]

RULE_EFFECTS: frozenset[RuleEffect] = frozenset({"mute", "project", "keep"})

THREAD_STATUSES: frozenset[ThreadStatus] = frozenset(
    {"new", "review", "approve", "triaged", "mute", "muted"}
)
TRIAGE_BUCKETS: frozenset[TriageBucket] = frozenset(
    {"", "decision", "action", "fyi", "unmatched"}
)
WAITING_ON_VALUES: frozenset[WaitingOn] = frozenset({"", "us", "party", "none"})
ACTION_KINDS: frozenset[ActionKind] = frozenset(
    {
        "log_note",
        "create_task",
        "update_waiting_on",
        "flag_change_order",
        "link_thread",
    }
)

ALLOWED_TRANSITIONS: dict[ThreadStatus, frozenset[ThreadStatus]] = {
    "new": frozenset({"review", "approve", "triaged", "mute", "muted"}),
    "review": frozenset({"new", "approve", "triaged", "mute"}),
    "approve": frozenset({"triaged", "review", "mute", "new"}),
    "triaged": frozenset({"new", "review", "mute"}),
    "mute": frozenset({"muted", "new", "review", "triaged"}),
    "muted": frozenset({"new", "review"}),
}

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _parse_iso(ts: str) -> datetime | None:
    s = ts.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_after_iso(candidate: str, reference: str) -> bool:
    cand_dt = _parse_iso(candidate)
    ref_dt = _parse_iso(reference)
    if cand_dt is not None and ref_dt is not None:
        return cand_dt > ref_dt
    return candidate.strip() > reference.strip()


def transition_status(current: ThreadStatus, target: ThreadStatus) -> ThreadStatus:
    if current not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Unknown current status: {current!r}")
    if target not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Unknown target status: {target!r}")
    if current == target:
        return current
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ValueError(f"Invalid status transition: {current!r} -> {target!r}")
    return target


def next_status_on_reply(
    current: ThreadStatus,
    last_triaged_at: str,
    message_sent_at: str,
) -> ThreadStatus:
    if current not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Unknown current status: {current!r}")
    if current in ("mute", "muted"):
        return current
    if current == "triaged":
        if not message_sent_at.strip():
            return "triaged"
        if not last_triaged_at.strip() or _is_after_iso(message_sent_at, last_triaged_at):
            return "new"
        return "triaged"
    return current


def canonical_source_ref(
    message_id: str,
    thread_id: str,
    sent_at: str,
    from_email: str,
) -> str:
    payload = "|".join(
        (
            message_id.strip(),
            thread_id.strip(),
            sent_at.strip(),
            from_email.strip().lower(),
        )
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"msg:{digest}"


def action_dedupe_key(thread_id: str, kind: str, target: str, text: str) -> str:
    normalized_text = " ".join(text.split())
    payload = "|".join(
        (
            thread_id.strip(),
            kind.strip().lower(),
            target.strip(),
            normalized_text,
        )
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"act:{digest}"


def slugify(text: str, max_len: int = 48) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = _NON_ALNUM_RE.sub("-", ascii_text).strip("-")
    if max_len > 0 and len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "untitled"


def thread_filename(date_iso: str, subject: str, thread_id: str) -> str:
    m = _DATE_PREFIX_RE.match(date_iso.strip())
    date_part = m.group(1) if m else "0000-00-00"
    slug = slugify(subject, max_len=48)
    suffix = hashlib.sha256(thread_id.strip().encode("utf-8")).hexdigest()[:8]
    return f"{date_part}-{slug}-{suffix}.md"


@dataclass(frozen=True)
class RawMessage:
    message_id: str
    thread_id: str
    sent_at: str
    from_email: str
    from_name: str = ""
    subject: str = ""
    to_addrs: tuple[str, ...] = ()
    cc_addrs: tuple[str, ...] = ()
    snippet: str = ""
    body_text: str = ""
    labels: tuple[str, ...] = ()
    source_ref: str = ""
    is_bulk: bool = False
    list_unsubscribe: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.to_addrs, tuple):
            object.__setattr__(self, "to_addrs", tuple(self.to_addrs))
        if not isinstance(self.cc_addrs, tuple):
            object.__setattr__(self, "cc_addrs", tuple(self.cc_addrs))
        if not isinstance(self.labels, tuple):
            object.__setattr__(self, "labels", tuple(self.labels))
        if not self.source_ref:
            ref = canonical_source_ref(
                self.message_id,
                self.thread_id,
                self.sent_at,
                self.from_email,
            )
            object.__setattr__(self, "source_ref", ref)

    def body_hash(self) -> str:
        return hashlib.sha256(self.body_text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ThreadFrontmatter:
    type: str = "email-thread"
    thread_id: str = ""
    subject: str = ""
    status: ThreadStatus = "new"
    bucket: TriageBucket = ""
    project: str = ""
    people: tuple[str, ...] = ()
    from_email: str = ""
    from_name: str = ""
    waiting_on: WaitingOn = ""
    last_date: str = ""
    last_message_id: str = ""
    message_count: int = 0
    triaged_at: str = ""
    summary: str = ""
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.people, tuple):
            object.__setattr__(self, "people", tuple(self.people))
        if not isinstance(self.tags, tuple):
            object.__setattr__(self, "tags", tuple(self.tags))


@dataclass(frozen=True)
class ProposedAction:
    checked: bool
    kind: ActionKind
    target: str
    text: str
    action_key: str = ""


@dataclass(frozen=True)
class MailRule:
    field: RuleField
    pattern: str
    effect: RuleEffect
    value: str = ""


@dataclass(frozen=True)
class SyncResult:
    fetched_messages: int = 0
    new_messages: int = 0
    created_threads: int = 0
    updated_threads: int = 0
    muted_threads: int = 0
    reopened_threads: int = 0
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.errors, tuple):
            object.__setattr__(self, "errors", tuple(self.errors))


@dataclass(frozen=True)
class ApplyResult:
    processed_threads: int = 0
    applied_actions: int = 0
    skipped_actions: int = 0
    muted_threads: int = 0
    triaged_threads: int = 0
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.errors, tuple):
            object.__setattr__(self, "errors", tuple(self.errors))


def _rule_matches(msg: RawMessage, rule: MailRule) -> bool:
    pattern = rule.pattern.strip().lower()
    if not pattern:
        return False
    sender = msg.from_email.strip().lower()
    domain = sender.split("@", 1)[1] if "@" in sender else ""
    subject = msg.subject.lower()

    if rule.field == "from":
        return fnmatch.fnmatchcase(sender, pattern)
    if rule.field == "domain":
        clean_pattern = pattern.lstrip("@")
        return bool(domain) and fnmatch.fnmatchcase(domain, clean_pattern)
    if rule.field == "subject":
        return fnmatch.fnmatchcase(subject, pattern)
    return False


def match_rule(msg: RawMessage, rules: list[MailRule]) -> MailRule | None:
    for effect in ("keep", "mute", "project"):
        for rule in rules:
            if rule.effect == effect and _rule_matches(msg, rule):
                return rule
    return None


def evaluate_rules(
    msg: RawMessage,
    rules: list[MailRule],
    *,
    auto_mute_bulk: bool = True,
) -> tuple[bool, str]:
    has_keep = False
    has_mute = False
    project_override = ""

    for rule in rules:
        if not _rule_matches(msg, rule):
            continue
        if rule.effect == "keep":
            has_keep = True
        elif rule.effect == "mute":
            has_mute = True
        elif rule.effect == "project" and rule.value and not project_override:
            project_override = rule.value

    if has_keep:
        should_mute = False
    elif has_mute:
        should_mute = True
    elif auto_mute_bulk and msg.is_bulk:
        should_mute = True
    else:
        should_mute = False

    return should_mute, project_override
