from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import cast

from pmail.domain import MailRule, RuleEffect, RuleField

_VALID_FIELDS = frozenset({"from", "domain", "subject"})
_VALID_EFFECTS = frozenset({"mute", "project"})
_SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")

_DEFAULT_HEADER = (
    "# Mail Rules\n\n"
    "| Field | Pattern | Effect | Value |\n"
    "| --- | --- | --- | --- |\n"
)


def _split_table_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not stripped or "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(_SEPARATOR_CELL_RE.match(c) for c in cells)


def _is_header_row(cells: list[str]) -> bool:
    if len(cells) < 3:
        return False
    lowered = [c.lower() for c in cells[:4]]
    return lowered[0] == "field" and lowered[1] == "pattern" and lowered[2] == "effect"


def parse_mail_rules(markdown: str) -> list[MailRule]:
    rules: list[MailRule] = []
    for line in markdown.splitlines():
        cells = _split_table_row(line)
        if not cells or len(cells) < 3:
            continue
        if _is_separator_row(cells) or _is_header_row(cells):
            continue
        field = cells[0].lower()
        pattern = cells[1].strip()
        effect = cells[2].lower()
        value = cells[3].strip() if len(cells) >= 4 else ""
        if field not in _VALID_FIELDS or effect not in _VALID_EFFECTS or not pattern:
            continue
        rules.append(
            MailRule(
                field=cast(RuleField, field),
                pattern=pattern,
                effect=cast(RuleEffect, effect),
                value=value,
            )
        )
    return rules


def load_mail_rules(path: Path) -> list[MailRule]:
    if not path.is_file():
        return []
    return parse_mail_rules(path.read_text(encoding="utf-8"))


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


def append_mute_rule(path: Path, from_email: str) -> bool:
    email = from_email.strip().lower()
    if not email or "\n" in email or "\r" in email or "|" in email:
        raise ValueError(f"Invalid email address for mute rule: {from_email!r}")

    existing_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    existing_rules = parse_mail_rules(existing_text)
    for rule in existing_rules:
        if (
            rule.field == "from"
            and rule.effect == "mute"
            and rule.pattern.strip().lower() == email
        ):
            return False

    new_row = f"| from | {email} | mute | |"

    if not existing_text.strip():
        updated = f"{_DEFAULT_HEADER}{new_row}\n"
        _atomic_write_text(path, updated)
        return True

    lines = existing_text.splitlines()
    last_table_idx = -1
    for idx, line in enumerate(lines):
        cells = _split_table_row(line)
        if cells is not None and len(cells) >= 3:
            last_table_idx = idx

    if last_table_idx != -1:
        lines.insert(last_table_idx + 1, new_row)
        updated = "\n".join(lines) + "\n"
    else:
        sep = "\n\n" if existing_text.endswith("\n") else "\n\n"
        updated = (
            existing_text.rstrip("\n")
            + sep
            + "| Field | Pattern | Effect | Value |\n"
            + "| --- | --- | --- | --- |\n"
            + new_row
            + "\n"
        )

    _atomic_write_text(path, updated)
    return True
