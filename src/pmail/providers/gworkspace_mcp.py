from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any

from pmail.domain import RawMessage
from pmail.providers.base import detect_bulk_message, html_to_text, looks_like_html, make_snippet

_DEFAULT_MCP_URL = "http://127.0.0.1:8765/mcp"
_PROTOCOL_VERSION = "2025-03-26"
_BATCH_SIZE = 25
_CURSOR_OVERLAP_SECONDS = 300

_SEARCH_MSG_ID_RE = re.compile(r"^\s*(?:\d+\.\s*)?Message ID:\s*(\S+)", re.IGNORECASE)
_SEARCH_THREAD_ID_RE = re.compile(r"^\s*Thread ID:\s*(\S+)", re.IGNORECASE)
_PAGE_TOKEN_RE = re.compile(
    r"""page_token\s*(?:=\s*['"]([^'"]+)['"]|[:=]\s*([^\s,'"`)]+))""",
    re.IGNORECASE,
)
_BLOCK_START_RE = re.compile(r"(?m)^Message ID:\s+(\S+)[ \t]*$")
_VALID_FALLBACK_MSG_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_BODY_MARKER_RE = re.compile(r"(?m)^---\s*BODY\s*---\s*$")
_TRAILING_DIVIDER_RE = re.compile(r"(?:\n|^)---\s*$")


def _get_header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    target = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v)
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
    return ""


def _parse_sse_payloads(text: str) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw:
            return
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        if isinstance(obj, dict):
            payloads.append(obj)

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            flush()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    flush()
    return payloads


def _parse_rpc_response(
    raw_bytes: bytes,
    content_type: str,
    expected_id: int | None,
) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}

    is_sse = "text/event-stream" in content_type.lower() or (
        not text.startswith("{")
        and any(ln.startswith("data:") for ln in text.splitlines())
    )
    if is_sse:
        payloads = _parse_sse_payloads(text)
        if expected_id is not None:
            for item in payloads:
                if item.get("id") == expected_id:
                    return item
        for item in reversed(payloads):
            if "result" in item or "error" in item:
                return item
        if payloads:
            return payloads[-1]
        raise RuntimeError("MCP SSE response did not contain a JSON-RPC payload.")

    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise RuntimeError("MCP JSON response must be an object.")
    return parsed


def _parse_rfc2822_date(raw_date: str) -> tuple[str, int | None]:
    cleaned = raw_date.strip()
    if not cleaned:
        return "", None
    try:
        dt = parsedate_to_datetime(cleaned)
    except (TypeError, ValueError, IndexError):
        return "", None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    iso = dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return iso, int(dt.timestamp())


def _cursor_to_epoch(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    s = cursor.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def _parse_search_results(text: str) -> tuple[list[tuple[str, str]], str | None]:
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    current_msg_id = ""
    current_thread_id = ""

    def flush() -> None:
        nonlocal current_msg_id, current_thread_id
        if current_msg_id and current_msg_id not in seen:
            seen.add(current_msg_id)
            entries.append((current_msg_id, current_thread_id or current_msg_id))
        current_msg_id = ""
        current_thread_id = ""

    for line in text.replace("\r\n", "\n").splitlines():
        m_msg = _SEARCH_MSG_ID_RE.match(line)
        if m_msg:
            flush()
            current_msg_id = m_msg.group(1).strip()
            continue
        m_thr = _SEARCH_THREAD_ID_RE.match(line)
        if m_thr and current_msg_id:
            current_thread_id = m_thr.group(1).strip()
    flush()

    next_token: str | None = None
    m_tok = _PAGE_TOKEN_RE.search(text)
    if m_tok:
        raw_tok = m_tok.group(1) or m_tok.group(2) or ""
        cleaned = raw_tok.strip().rstrip(".,;")
        if cleaned:
            next_token = cleaned

    return entries, next_token


def _parse_batch_messages(
    text: str,
    thread_map: dict[str, str],
    expected_ids: set[str] | None = None,
) -> tuple[list[RawMessage], list[int]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    effective_expected = expected_ids if expected_ids is not None else set(thread_map.keys())
    matches = []
    for candidate in _BLOCK_START_RE.finditer(normalized):
        captured_id = candidate.group(1).strip()
        if effective_expected:
            if captured_id in effective_expected:
                matches.append(candidate)
        elif _VALID_FALLBACK_MSG_ID_RE.match(captured_id):
            matches.append(candidate)
    if not matches:
        return [], []

    messages: list[RawMessage] = []
    epochs: list[int] = []

    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(normalized)
        block = normalized[start:end]

        parts = _BODY_MARKER_RE.split(block, maxsplit=1)
        header_section = parts[0]
        body_section = parts[1] if len(parts) > 1 else ""

        headers: dict[str, str] = {}
        for line in header_section.splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            norm_key = key.strip().lower()
            if norm_key and norm_key not in headers:
                headers[norm_key] = val.strip()

        gmail_id = headers.get("message id", "").strip()
        if not gmail_id:
            continue

        rfc_id = headers.get("message-id", "").strip().strip("<>")
        message_id = rfc_id or gmail_id
        thread_id = thread_map.get(gmail_id) or gmail_id
        sent_at, epoch = _parse_rfc2822_date(headers.get("date", ""))
        if epoch is not None:
            epochs.append(epoch)

        from_name, from_email = parseaddr(headers.get("from", ""))
        to_addrs = tuple(addr for _, addr in getaddresses([headers.get("to", "")]) if addr)
        cc_addrs = tuple(addr for _, addr in getaddresses([headers.get("cc", "")]) if addr)
        subject = headers.get("subject", "").strip()

        body_clean = _TRAILING_DIVIDER_RE.sub("", body_section.rstrip()).strip()
        if looks_like_html(body_clean):
            body_clean = html_to_text(body_clean)
        snippet = make_snippet(body_clean)

        raw_labels = headers.get("labels", "") or headers.get("label", "")
        labels = tuple(lbl.strip() for lbl in raw_labels.split(",") if lbl.strip())
        is_bulk, list_unsubscribe = detect_bulk_message(headers, labels)

        messages.append(
            RawMessage(
                message_id=message_id,
                thread_id=thread_id,
                sent_at=sent_at,
                from_email=from_email.lower(),
                from_name=from_name,
                subject=subject,
                to_addrs=to_addrs,
                cc_addrs=cc_addrs,
                snippet=snippet,
                body_text=body_clean,
                labels=labels,
                is_bulk=is_bulk,
                list_unsubscribe=list_unsubscribe,
            )
        )

    return messages, epochs


class GoogleWorkspaceMcpProvider:
    name: str = "google-workspace-mcp"

    def __init__(
        self,
        user_google_email: str = "",
        mcp_url: str = _DEFAULT_MCP_URL,
        query: str = "",
        max_messages: int = 100,
        timeout: int = 60,
        urlopen: Callable[..., Any] | None = None,
    ) -> None:
        self.user_google_email = user_google_email.strip()
        self.mcp_url = (mcp_url or _DEFAULT_MCP_URL).strip()
        self.query = query.strip()
        self.max_messages = max(1, int(max_messages))
        self.timeout = timeout
        self._urlopen = urlopen or urllib.request.urlopen
        self._session_id: str | None = None
        self._initialized = False
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        expect_response: bool = True,
    ) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        req = urllib.request.Request(
            self.mcp_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with self._urlopen(req, timeout=self.timeout) as resp:
            session_id = _get_header(resp, "Mcp-Session-Id").strip()
            if session_id:
                self._session_id = session_id
            content_type = _get_header(resp, "Content-Type")
            raw_bytes = resp.read()

        if not expect_response:
            return {}
        expected_id = payload.get("id") if isinstance(payload.get("id"), int) else None
        return _parse_rpc_response(raw_bytes, content_type, expected_id)

    def _ensure_session(self) -> None:
        if self._initialized:
            return
        init_resp = self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pmail-vault", "version": "0.1.0"},
                },
            }
        )
        if init_resp.get("error"):
            raise RuntimeError(f"MCP initialize failed: {init_resp['error']}")
        self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            },
            expect_response=False,
        )
        self._initialized = True

    def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        self._ensure_session()
        resp = self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments,
                },
            }
        )
        if resp.get("error"):
            raise RuntimeError(f"MCP error calling {tool_name}: {resp['error']}")

        result = resp.get("result") or {}
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        text = "\n".join(parts)
        if result.get("isError"):
            raise RuntimeError(f"MCP tool {tool_name} failed: {text}")
        return text

    def _build_query(self, cursor_epoch: int | None, lookback_days: int) -> str:
        if cursor_epoch is not None:
            time_filter = f"after:{max(0, cursor_epoch - _CURSOR_OVERLAP_SECONDS)}"
        else:
            time_filter = f"newer_than:{max(lookback_days, 1)}d"
        if self.query:
            return f"{time_filter} {self.query}"
        return time_filter

    def _search_messages(self, query: str) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        page_token: str | None = None

        while len(entries) < self.max_messages:
            remaining = self.max_messages - len(entries)
            args: dict[str, Any] = {
                "query": query,
                "user_google_email": self.user_google_email,
                "page_size": min(50, remaining),
            }
            if page_token:
                args["page_token"] = page_token

            text = self._call_tool("search_gmail_messages", args)
            page_entries, next_token = _parse_search_results(text)
            if not page_entries:
                break

            for msg_id, thread_id in page_entries:
                if msg_id not in seen_ids:
                    seen_ids.add(msg_id)
                    entries.append((msg_id, thread_id))
                    if len(entries) >= self.max_messages:
                        break

            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token

        return entries

    def fetch_new(
        self,
        cursor: str | None,
        lookback_days: int = 14,
    ) -> tuple[list[RawMessage], str | None]:
        if not self.user_google_email:
            raise ValueError(
                "google-workspace-mcp provider requires mailbox_email (user_google_email)."
            )

        cursor_epoch = _cursor_to_epoch(cursor)
        query = self._build_query(cursor_epoch, lookback_days)
        search_entries = self._search_messages(query)
        if not search_entries:
            return [], cursor

        thread_map = {msg_id: thread_id for msg_id, thread_id in search_entries}
        ordered_ids = [msg_id for msg_id, _ in search_entries]

        messages: list[RawMessage] = []
        epochs: list[int] = []
        for idx in range(0, len(ordered_ids), _BATCH_SIZE):
            batch_ids = ordered_ids[idx : idx + _BATCH_SIZE]
            text = self._call_tool(
                "get_gmail_messages_content_batch",
                {
                    "message_ids": batch_ids,
                    "user_google_email": self.user_google_email,
                    "format": "full",
                    "body_format": "text",
                },
            )
            batch_msgs, batch_epochs = _parse_batch_messages(
                text,
                thread_map,
                expected_ids=set(batch_ids),
            )
            messages.extend(batch_msgs)
            epochs.extend(batch_epochs)

        if not messages:
            return [], cursor

        next_cursor = cursor
        if epochs:
            newest = max(epochs)
            if cursor_epoch is not None:
                newest = max(newest, cursor_epoch)
            next_cursor = str(newest)
        return messages, next_cursor

    def thread_url(self, thread_id: str, message_id: str = "") -> str:
        del message_id
        clean = thread_id.strip()
        if not clean:
            return ""
        return f"https://mail.google.com/mail/u/0/#all/{clean}"
