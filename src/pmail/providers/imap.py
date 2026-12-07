from __future__ import annotations

import email
import email.policy
import imaplib
import os
import re
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any

from pmail.domain import RawMessage
from pmail.providers.base import detect_bulk_message, html_to_text, make_snippet

_GM_THRID_RE = re.compile(rb"X-GM-THRID\s+(\d+)", re.IGNORECASE)
_MSG_ID_TOKEN_RE = re.compile(r"<[^>]+>")


def _decode_header_str(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def _parse_rfc2822_iso(raw_date: str | None) -> str:
    if not raw_date:
        return ""
    try:
        dt = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError, IndexError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _extract_body_text(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            if disposition == "attachment":
                continue
            ctype = (part.get_content_type() or "").lower()
            payload = part.get_payload(decode=True)
            if not isinstance(payload, (bytes, bytearray)):
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            ctype = (msg.get_content_type() or "text/plain").lower()
            if ctype == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n\n".join(p.strip() for p in plain_parts if p.strip()).strip()
    if html_parts:
        return html_to_text("\n".join(html_parts))
    return ""


def _resolve_thread_id(msg: Message, gm_thrid: str | None, fallback_uid: str) -> str:
    if gm_thrid:
        try:
            return format(int(gm_thrid), "x")
        except ValueError:
            return gm_thrid

    refs = msg.get("References") or ""
    ref_ids = _MSG_ID_TOKEN_RE.findall(refs)
    if ref_ids:
        return ref_ids[0].strip("<>")

    in_reply_to = msg.get("In-Reply-To") or ""
    reply_ids = _MSG_ID_TOKEN_RE.findall(in_reply_to)
    if reply_ids:
        return reply_ids[0].strip("<>")

    message_id = (msg.get("Message-ID") or "").strip()
    if message_id:
        return message_id.strip("<>")

    return f"imap-uid-{fallback_uid}"


def _extract_fetch_parts(fetch_data: list[Any]) -> tuple[bytes | None, str | None]:
    raw_bytes: bytes | None = None
    gm_thrid: str | None = None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2:
            meta, payload = item[0], item[1]
            if isinstance(meta, (bytes, bytearray)):
                m = _GM_THRID_RE.search(bytes(meta))
                if m:
                    gm_thrid = m.group(1).decode("ascii", errors="ignore")
            if isinstance(payload, (bytes, bytearray)):
                raw_bytes = bytes(payload)
        elif isinstance(item, (bytes, bytearray)):
            m = _GM_THRID_RE.search(bytes(item))
            if m and not gm_thrid:
                gm_thrid = m.group(1).decode("ascii", errors="ignore")
    return raw_bytes, gm_thrid


class ImapProvider:
    name: str = "imap"

    def __init__(
        self,
        host: str,
        username: str,
        password: str = "",
        password_env: str = "PMAIL_IMAP_PASSWORD",
        port: int = 993,
        folder: str = "INBOX",
        use_ssl: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.host = host
        self.username = username
        self.password = password
        self.password_env = password_env or "PMAIL_IMAP_PASSWORD"
        self.port = port
        self.folder = folder or "INBOX"
        self.use_ssl = use_ssl
        self._client_factory = client_factory

    def _resolve_password(self) -> str:
        if self.password:
            return self.password
        env_val = os.environ.get(self.password_env, "") or os.environ.get("PMAIL_IMAP_PASSWORD", "")
        if not env_val:
            raise RuntimeError(
                f"IMAP password not configured. Set {self.password_env} in your environment."
            )
        return env_val

    def _connect(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self.host, self.port)
        if self.use_ssl:
            return imaplib.IMAP4_SSL(self.host, self.port)
        return imaplib.IMAP4(self.host, self.port)

    def fetch_new(
        self,
        cursor: str | None,
        lookback_days: int = 14,
    ) -> tuple[list[RawMessage], str | None]:
        if not self.host or not self.username:
            raise RuntimeError("IMAP provider requires imap_host and imap_username in config.")

        password = self._resolve_password()
        client = self._connect()
        try:
            client.login(self.username, password)
            status, _ = client.select(self.folder, readonly=True)
            if status != "OK":
                raise RuntimeError(f"Failed to select IMAP folder {self.folder!r}")

            last_uid: int | None = None
            if cursor and cursor.strip():
                raw_cur = cursor.strip()
                if raw_cur.startswith("uid:"):
                    raw_cur = raw_cur[4:]
                if raw_cur.isdigit():
                    last_uid = int(raw_cur)

            if last_uid is not None:
                typ, search_data = client.uid("SEARCH", None, "UID", f"{last_uid + 1}:*")
            else:
                since_dt = datetime.now(timezone.utc) - timedelta(days=max(lookback_days, 1))
                since_str = since_dt.strftime("%d-%b-%Y")
                typ, search_data = client.uid("SEARCH", None, "SINCE", since_str)

            if typ != "OK" or not search_data or not search_data[0]:
                return [], cursor

            uid_tokens = search_data[0].decode("ascii", errors="ignore").split()
            uids: list[int] = []
            for tok in uid_tokens:
                if tok.isdigit():
                    uid_int = int(tok)
                    if last_uid is None or uid_int > last_uid:
                        uids.append(uid_int)
            uids.sort()

            if not uids:
                return [], cursor

            messages: list[RawMessage] = []
            max_uid = last_uid or 0
            try_gm_thrid = "gmail" in self.host.lower() or "googlemail" in self.host.lower()

            for uid_int in uids:
                uid_str = str(uid_int)
                fetch_data: list[Any] = []
                if try_gm_thrid:
                    try:
                        ftyp, fetch_data = client.uid("FETCH", uid_str, "(RFC822 X-GM-THRID)")
                        if ftyp != "OK":
                            try_gm_thrid = False
                    except imaplib.IMAP4.error:
                        try_gm_thrid = False

                if not try_gm_thrid or not fetch_data:
                    ftyp, fetch_data = client.uid("FETCH", uid_str, "(RFC822)")
                    if ftyp != "OK":
                        continue

                raw_bytes, gm_thrid = _extract_fetch_parts(fetch_data)
                if not raw_bytes:
                    continue

                parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                raw_msg_id = (parsed.get("Message-ID") or "").strip().strip("<>")
                message_id = raw_msg_id or f"imap-uid-{uid_str}"
                thread_id = _resolve_thread_id(parsed, gm_thrid, uid_str)
                sent_at = _parse_rfc2822_iso(parsed.get("Date"))
                from_name, from_email = parseaddr(_decode_header_str(parsed.get("From")))
                to_addrs = tuple(
                    addr for _, addr in getaddresses([_decode_header_str(parsed.get("To"))]) if addr
                )
                cc_addrs = tuple(
                    addr for _, addr in getaddresses([_decode_header_str(parsed.get("Cc"))]) if addr
                )
                subject = _decode_header_str(parsed.get("Subject"))
                body_text = _extract_body_text(parsed)
                snippet = make_snippet(body_text)
                labels = (self.folder,)
                bulk_headers = {
                    "list-unsubscribe": _decode_header_str(parsed.get("List-Unsubscribe")),
                    "precedence": _decode_header_str(parsed.get("Precedence")),
                    "auto-submitted": _decode_header_str(parsed.get("Auto-Submitted")),
                }
                is_bulk, list_unsubscribe = detect_bulk_message(bulk_headers, labels)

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
                        body_text=body_text,
                        labels=labels,
                        is_bulk=is_bulk,
                        list_unsubscribe=list_unsubscribe,
                    )
                )
                if uid_int > max_uid:
                    max_uid = uid_int

            next_cursor = str(max_uid) if max_uid else cursor
            return messages, next_cursor
        finally:
            try:
                client.logout()
            except Exception:
                pass

    def thread_url(self, thread_id: str, message_id: str = "") -> str:
        del thread_id
        clean_id = message_id.strip().strip("<>")
        if not clean_id or clean_id.startswith("imap-uid-"):
            return ""
        encoded = urllib.parse.quote(clean_id, safe="")
        return f"https://mail.google.com/mail/u/0/#search/rfc822msgid:{encoded}"
