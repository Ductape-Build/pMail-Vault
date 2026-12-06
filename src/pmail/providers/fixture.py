from __future__ import annotations

import json
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from pmail.domain import RawMessage
from pmail.providers.base import html_to_text, looks_like_html, make_snippet


def _as_tuple(val: Any) -> tuple[str, ...]:
    if val is None:
        return ()
    if isinstance(val, str):
        parts = [p.strip() for p in val.split(",") if p.strip()]
        return tuple(parts)
    if isinstance(val, (list, tuple)):
        return tuple(str(v).strip() for v in val if str(v).strip())
    return ()


def _parse_fixture_message(item: dict[str, Any], index: int) -> RawMessage:
    message_id = str(item.get("message_id") or item.get("id") or f"fixture-msg-{index + 1}")
    thread_id = str(item.get("thread_id") or message_id)
    sent_at = str(item.get("sent_at") or item.get("date") or "")

    from_email = str(item.get("from_email") or "")
    from_name = str(item.get("from_name") or "")
    if not from_email and item.get("from"):
        parsed_name, parsed_addr = parseaddr(str(item["from"]))
        from_email = parsed_addr or str(item["from"]).strip()
        if not from_name:
            from_name = parsed_name

    subject = str(item.get("subject") or "")
    to_addrs = _as_tuple(item.get("to_addrs", item.get("to")))
    cc_addrs = _as_tuple(item.get("cc_addrs", item.get("cc")))
    labels = _as_tuple(item.get("labels"))

    body_text = str(item.get("body_text") or item.get("body") or "")
    body_html = str(item.get("body_html") or "")
    if not body_text and body_html:
        body_text = html_to_text(body_html)
    elif looks_like_html(body_text):
        body_text = html_to_text(body_text)

    snippet = str(item.get("snippet") or "") or make_snippet(body_text)
    source_ref = str(item.get("source_ref") or "")

    return RawMessage(
        message_id=message_id,
        thread_id=thread_id,
        sent_at=sent_at,
        from_email=from_email,
        from_name=from_name,
        subject=subject,
        to_addrs=to_addrs,
        cc_addrs=cc_addrs,
        snippet=snippet,
        body_text=body_text,
        labels=labels,
        source_ref=source_ref,
    )


class FixtureProvider:
    name: str = "fixture"

    def __init__(self, fixture_path: Path | str) -> None:
        self.fixture_path = Path(fixture_path)

    def fetch_new(
        self,
        cursor: str | None,
        lookback_days: int = 14,
    ) -> tuple[list[RawMessage], str | None]:
        del lookback_days
        raw_data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        if isinstance(raw_data, dict):
            raw_items = raw_data.get("messages", [])
        elif isinstance(raw_data, list):
            raw_items = raw_data
        else:
            raise ValueError(f"Unsupported fixture format in {self.fixture_path}")

        all_messages = [
            _parse_fixture_message(item, idx)
            for idx, item in enumerate(raw_items)
            if isinstance(item, dict)
        ]

        start_idx = 0
        if cursor is not None and cursor.strip():
            cur = cursor.strip()
            if cur.isdigit():
                start_idx = min(int(cur), len(all_messages))
            else:
                for idx, msg in enumerate(all_messages):
                    if msg.message_id == cur:
                        start_idx = idx + 1
                        break

        new_messages = all_messages[start_idx:]
        next_cursor = str(len(all_messages))
        return new_messages, next_cursor

    def thread_url(self, thread_id: str, message_id: str = "") -> str:
        del thread_id, message_id
        return ""
