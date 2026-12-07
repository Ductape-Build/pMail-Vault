from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping
from html.parser import HTMLParser
from typing import Protocol, runtime_checkable

from pmail.domain import RawMessage

_BULK_PRECEDENCE_VALUES = frozenset({"bulk", "list", "junk"})
_BULK_GMAIL_LABELS = frozenset({"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"})

_SKIP_TAGS = frozenset({"style", "script", "head", "noscript", "svg"})
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "table",
        "tr",
        "blockquote",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "ul",
        "ol",
        "pre",
    }
)
_BASE64_DATA_URI_RE = re.compile(
    r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=\s]{32,}",
    re.IGNORECASE,
)
_CID_PLACEHOLDER_RE = re.compile(r"\[cid:[^\]]+\]", re.IGNORECASE)
_HTML_DETECT_RE = re.compile(
    r"<\s*(?:!doctype\s+html|html|head|body|div|p|br|table|tr|td|style|span|a\s+href)\b",
    re.IGNORECASE,
)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TRAILING_WS_RE = re.compile(r"[ \t]+\n")


@runtime_checkable
class MailProvider(Protocol):
    name: str

    def fetch_new(
        self,
        cursor: str | None,
        lookback_days: int = 14,
    ) -> tuple[list[RawMessage], str | None]:
        ...


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if low == "br":
            self._parts.append("\n")
        elif low == "li":
            self._parts.append("\n- ")
        elif low in ("td", "th"):
            self._parts.append("\t")
        elif low in _BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if low in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = _BASE64_DATA_URI_RE.sub("", raw_html)
    parser = _HtmlTextExtractor()
    parser.feed(cleaned)
    parser.close()
    text = html.unescape(parser.text())
    text = _BASE64_DATA_URI_RE.sub("", text)
    text = _CID_PLACEHOLDER_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = _TRAILING_WS_RE.sub("\n", text)
    lines = [line.strip() if not line.strip() else line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def looks_like_html(text: str) -> bool:
    return bool(text and _HTML_DETECT_RE.search(text))


def make_snippet(text: str, max_len: int = 200) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def detect_bulk_message(
    headers: Mapping[str, str] | None = None,
    labels: Iterable[str] = (),
) -> tuple[bool, str]:
    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items()}
    list_unsubscribe = norm_headers.get("list-unsubscribe", "").strip()
    precedence = norm_headers.get("precedence", "").strip().lower()
    auto_submitted_raw = norm_headers.get("auto-submitted", "").strip().lower()
    auto_submitted = auto_submitted_raw.split(";", 1)[0].strip() if auto_submitted_raw else ""

    has_bulk_label = any(str(lbl).strip().upper() in _BULK_GMAIL_LABELS for lbl in labels)
    is_bulk = (
        bool(list_unsubscribe)
        or precedence in _BULK_PRECEDENCE_VALUES
        or (bool(auto_submitted) and auto_submitted != "no")
        or has_bulk_label
    )
    return is_bulk, list_unsubscribe
