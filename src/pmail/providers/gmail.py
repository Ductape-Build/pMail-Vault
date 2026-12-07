from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

from pmail.domain import RawMessage
from pmail.providers.base import detect_bulk_message, html_to_text, make_snippet

_GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"


def _b64url_decode(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    return raw.decode("utf-8", errors="replace")


def _extract_gmail_body(payload: dict[str, Any]) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        filename = part.get("filename") or ""
        parts = part.get("parts") or []

        if parts:
            for child in parts:
                if isinstance(child, dict):
                    walk(child)
            return

        if filename or not data:
            return

        decoded = _b64url_decode(str(data))
        if mime == "text/plain":
            plain_parts.append(decoded)
        elif mime == "text/html":
            html_parts.append(decoded)

    walk(payload)
    if plain_parts:
        return "\n\n".join(p.strip() for p in plain_parts if p.strip()).strip()
    if html_parts:
        return html_to_text("\n".join(html_parts))
    return ""


def _parse_gmail_date(date_header: str, internal_date_ms: str) -> str:
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, IndexError):
            pass
    if internal_date_ms and internal_date_ms.isdigit():
        dt = datetime.fromtimestamp(int(internal_date_ms) / 1000.0, tz=timezone.utc)
        return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return ""


def _headers_map(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for entry in payload.get("headers") or []:
        if isinstance(entry, dict) and entry.get("name"):
            headers[str(entry["name"]).lower()] = str(entry.get("value") or "")
    return headers


class GmailProvider:
    name: str = "gmail"

    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        refresh_token: str = "",
        access_token: str = "",
        token_path: Path | str | None = None,
        query: str = "",
        client_id_env: str = "PMAIL_GMAIL_CLIENT_ID",
        client_secret_env: str = "PMAIL_GMAIL_CLIENT_SECRET",
        refresh_token_env: str = "PMAIL_GMAIL_REFRESH_TOKEN",
        urlopen: Callable[..., Any] | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._access_token = access_token
        self._token_expires_at = time.time() + 3000 if access_token else 0.0
        self.token_path = Path(token_path) if token_path else None
        self.query = query.strip()
        self.client_id_env = client_id_env
        self.client_secret_env = client_secret_env
        self.refresh_token_env = refresh_token_env
        self._urlopen = urlopen or urllib.request.urlopen

    def _load_oauth_creds(self) -> tuple[str, str, str]:
        file_data: dict[str, Any] = {}
        if self.token_path and self.token_path.is_file():
            try:
                loaded = json.loads(self.token_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    file_data = loaded
            except (OSError, ValueError):
                pass

        cid = (
            self.client_id
            or os.environ.get(self.client_id_env, "")
            or str(file_data.get("client_id") or "")
        )
        csec = (
            self.client_secret
            or os.environ.get(self.client_secret_env, "")
            or str(file_data.get("client_secret") or "")
        )
        rtok = (
            self.refresh_token
            or os.environ.get(self.refresh_token_env, "")
            or str(file_data.get("refresh_token") or "")
        )
        return cid, csec, rtok

    def _get_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at - 30:
            return self._access_token

        cid, csec, rtok = self._load_oauth_creds()
        if not (cid and csec and rtok):
            raise RuntimeError(
                "Gmail OAuth credentials incomplete. Provide client_id, client_secret, and "
                "refresh_token via config, token file, or PMAIL_GMAIL_* env vars."
            )

        body = urllib.parse.urlencode(
            {
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rtok,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            _OAUTH_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self._urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        token = str(payload.get("access_token") or "")
        if not token:
            raise RuntimeError("Google OAuth token response did not include access_token.")
        expires_in = int(payload.get("expires_in", 3600))
        self._access_token = token
        self._token_expires_at = time.time() + expires_in
        return token

    def _api_get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        token = self._get_access_token()
        url = f"{_GMAIL_API_BASE}/{path.lstrip('/')}"
        if params:
            qs = urllib.parse.urlencode(
                [(k, str(v)) for k, v in params.items() if v is not None and v != ""]
            )
            if qs:
                url = f"{url}?{qs}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        with self._urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _list_ids_from_history(self, start_history_id: str) -> tuple[list[str], str | None]:
        msg_ids: list[str] = []
        seen: set[str] = set()
        page_token: str | None = None
        latest_history_id: str | None = start_history_id

        while True:
            params: dict[str, Any] = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
                "maxResults": 100,
            }
            if page_token:
                params["pageToken"] = page_token
            data = self._api_get("history", params)
            if data.get("historyId"):
                latest_history_id = str(data["historyId"])
            for record in data.get("history") or []:
                for added in record.get("messagesAdded") or []:
                    msg = added.get("message") or {}
                    mid = str(msg.get("id") or "")
                    if mid and mid not in seen:
                        seen.add(mid)
                        msg_ids.append(mid)
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return msg_ids, latest_history_id

    def _list_ids_recent(self, lookback_days: int) -> list[str]:
        query_parts = [f"newer_than:{max(lookback_days, 1)}d"]
        if self.query:
            query_parts.append(self.query)
        q = " ".join(query_parts)

        msg_ids: list[str] = []
        seen: set[str] = set()
        page_token: str | None = None

        while True:
            params: dict[str, Any] = {"q": q, "maxResults": 100}
            if page_token:
                params["pageToken"] = page_token
            data = self._api_get("messages", params)
            for item in data.get("messages") or []:
                mid = str(item.get("id") or "")
                if mid and mid not in seen:
                    seen.add(mid)
                    msg_ids.append(mid)
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return msg_ids

    def _fetch_message(self, gmail_id: str) -> RawMessage:
        data = self._api_get(f"messages/{urllib.parse.quote(gmail_id, safe='')}", {"format": "full"})
        payload = data.get("payload") or {}
        headers = _headers_map(payload)

        raw_rfc_id = headers.get("message-id", "").strip().strip("<>")
        message_id = raw_rfc_id or str(data.get("id") or gmail_id)
        thread_id = str(data.get("threadId") or message_id)
        sent_at = _parse_gmail_date(headers.get("date", ""), str(data.get("internalDate") or ""))
        from_name, from_email = parseaddr(headers.get("from", ""))
        to_addrs = tuple(addr for _, addr in getaddresses([headers.get("to", "")]) if addr)
        cc_addrs = tuple(addr for _, addr in getaddresses([headers.get("cc", "")]) if addr)
        subject = headers.get("subject", "").strip()
        body_text = _extract_gmail_body(payload)
        snippet = str(data.get("snippet") or "") or make_snippet(body_text)
        labels = tuple(str(lbl) for lbl in (data.get("labelIds") or []))
        is_bulk, list_unsubscribe = detect_bulk_message(headers, labels)

        return RawMessage(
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

    def fetch_new(
        self,
        cursor: str | None,
        lookback_days: int = 14,
    ) -> tuple[list[RawMessage], str | None]:
        profile = self._api_get("profile")
        current_history_id = str(profile.get("historyId") or "") or None

        msg_ids: list[str]
        next_cursor = current_history_id

        if cursor and cursor.strip():
            try:
                msg_ids, hist_cursor = self._list_ids_from_history(cursor.strip())
                next_cursor = hist_cursor or current_history_id or cursor
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    msg_ids = self._list_ids_recent(lookback_days)
                else:
                    raise
        else:
            msg_ids = self._list_ids_recent(lookback_days)

        messages = [self._fetch_message(mid) for mid in msg_ids]
        return messages, next_cursor

    def thread_url(self, thread_id: str, message_id: str = "") -> str:
        del message_id
        clean = thread_id.strip()
        if not clean:
            return ""
        return f"https://mail.google.com/mail/u/0/#all/{clean}"
