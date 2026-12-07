from __future__ import annotations

import base64
import email.message
import imaplib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from pmail.cli import build_parser
from pmail.providers.base import detect_bulk_message, html_to_text
from pmail.providers.gmail import GmailProvider
from pmail.providers.gworkspace_mcp import GoogleWorkspaceMcpProvider, _parse_batch_messages
from pmail.providers.imap import ImapProvider
from pmail.vault import VaultConfig, build_provider


def _b64url_encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _build_multipart_email(
    *,
    subject: str,
    sender: str,
    to: str,
    date: str,
    message_id: str,
    plain_body: str | None = None,
    html_body: str | None = None,
    references: str = "",
    in_reply_to: str = "",
    attachment_text: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    msg["Date"] = date
    msg["Message-ID"] = f"<{message_id}>"
    if references:
        msg["References"] = references
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    for key, val in (extra_headers or {}).items():
        msg[key] = val

    if plain_body is not None and html_body is not None:
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")
    elif plain_body is not None:
        msg.set_content(plain_body)
    elif html_body is not None:
        msg.set_content(html_body, subtype="html")

    if attachment_text is not None:
        msg.add_attachment(
            attachment_text.encode("utf-8"),
            maintype="text",
            subtype="plain",
            filename="notes.txt",
        )
    return msg.as_bytes()


class _StubImapClient:
    def __init__(
        self,
        records: dict[int, tuple[bytes, str | None]],
        *,
        fail_gm_thrid: bool = False,
    ) -> None:
        self.records = records
        self.fail_gm_thrid = fail_gm_thrid
        self.search_calls: list[tuple[Any, ...]] = []
        self.fetch_calls: list[tuple[str, str]] = []
        self.logged_out = False

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        assert username and password
        return "OK", [b"Logged in"]

    def select(self, folder: str, readonly: bool = True) -> tuple[str, list[bytes]]:
        return "OK", [str(len(self.records)).encode("ascii")]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.upper()
        if cmd == "SEARCH":
            self.search_calls.append(args)
            all_uids = sorted(self.records.keys())
            if len(args) >= 3 and args[1] == "UID":
                start = int(str(args[2]).split(":")[0])
                # Emulate RFC 3501 quirk where server may include highest UID even if < start.
                matched = [u for u in all_uids if u >= start]
                if not matched and all_uids:
                    matched = [all_uids[-1]]
            else:
                matched = all_uids
            token_bytes = " ".join(str(u) for u in matched).encode("ascii")
            return "OK", [token_bytes]

        if cmd == "FETCH":
            uid_str, spec = str(args[0]), str(args[1])
            self.fetch_calls.append((uid_str, spec))
            if "X-GM-THRID" in spec and self.fail_gm_thrid:
                raise imaplib.IMAP4.error("Unknown fetch item X-GM-THRID")
            uid_int = int(uid_str)
            raw_bytes, gm_thrid = self.records[uid_int]
            if "X-GM-THRID" in spec and gm_thrid is not None:
                meta = f"{uid_int} (X-GM-THRID {gm_thrid} RFC822 {{{len(raw_bytes)}}})".encode("ascii")
            else:
                meta = f"{uid_int} (RFC822 {{{len(raw_bytes)}}})".encode("ascii")
            return "OK", [(meta, raw_bytes), b")"]

        raise AssertionError(f"Unexpected IMAP command: {command}")

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"Logging out"]


class _StubHttpResponse:
    def __init__(
        self,
        payload: dict[str, Any] | bytes | str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(payload, bytes):
            self._bytes = payload
        elif isinstance(payload, str):
            self._bytes = payload.encode("utf-8")
        else:
            self._bytes = json.dumps(payload).encode("utf-8")
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _StubHttpResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        pass


class HtmlToTextTests(unittest.TestCase):
    def test_html_to_text_strips_noise_and_preserves_readable_content(self) -> None:
        huge_b64 = "A" * 64
        raw_html = f"""<!DOCTYPE html>
<html>
<head>
  <title>Ignored Head Title</title>
  <style>.secret {{ color: red; font-size: 14px; }}</style>
  <script>alert("xss-should-not-appear");</script>
</head>
<body>
  <p>Hello &amp; welcome to Oak Street.</p>
  <svg><text>SVG Noise</text></svg>
  <noscript>Enable JavaScript</noscript>
  <div>Inline image: [cid:image001.png@01DB1234] and data:image/png;base64,{huge_b64}</div>
  <ul>
    <li>Cabinet install: Dec 12</li>
    <li>Countertop template: Dec 15</li>
  </ul>
</body>
</html>"""
        text = html_to_text(raw_html)
        self.assertIn("Hello & welcome to Oak Street.", text)
        self.assertIn("- Cabinet install: Dec 12", text)
        self.assertIn("- Countertop template: Dec 15", text)
        for forbidden in (
            "Ignored Head Title",
            "color: red",
            "xss-should-not-appear",
            "SVG Noise",
            "Enable JavaScript",
            "cid:image001",
            "data:image/png;base64",
            huge_b64,
        ):
            self.assertNotIn(forbidden, text)


class ImapProviderTests(unittest.TestCase):
    def test_imap_gmail_parses_x_gm_thrid_multipart_cursor_and_url(self) -> None:
        msg1 = _build_multipart_email(
            subject="Window Package Quote",
            sender="Pat Glazier <pat@windows.example>",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 14:00:00 +0000",
            message_id="win-1@windows.example",
            plain_body="Plain text quote: $14,500 total.",
            html_body="<p>HTML version should not win over plain text</p>",
            attachment_text="Attachment body must not appear in email text.",
        )
        msg2 = _build_multipart_email(
            subject="HTML Only Update",
            sender="billing@supply.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 15:00:00 +0000",
            message_id="inv-2@supply.example",
            html_body="<html><style>p{margin:0}</style><body><p>Invoice #882 attached [cid:logo.png].</p></body></html>",
        )
        thrid_dec = "184467440737095516"
        expected_hex = format(int(thrid_dec), "x")

        client = _StubImapClient({10: (msg1, thrid_dec), 12: (msg2, "255")})
        provider = ImapProvider(
            host="imap.gmail.com",
            username="owner@example.com",
            password="app-password",
            client_factory=lambda host, port: client,
        )

        msgs, cursor = provider.fetch_new(cursor=None, lookback_days=7)
        self.assertTrue(client.logged_out)
        self.assertEqual(cursor, "12")
        self.assertEqual(len(msgs), 2)

        self.assertEqual(msgs[0].thread_id, expected_hex)
        self.assertEqual(msgs[0].message_id, "win-1@windows.example")
        self.assertEqual(msgs[0].from_email, "pat@windows.example")
        self.assertEqual(msgs[0].from_name, "Pat Glazier")
        self.assertEqual(msgs[0].sent_at, "2026-12-06T14:00:00Z")
        self.assertIn("Plain text quote: $14,500 total.", msgs[0].body_text)
        self.assertNotIn("HTML version should not win", msgs[0].body_text)
        self.assertNotIn("Attachment body must not appear", msgs[0].body_text)

        self.assertEqual(msgs[1].thread_id, "ff")
        self.assertIn("Invoice #882 attached", msgs[1].body_text)
        self.assertNotIn("cid:logo.png", msgs[1].body_text)

        client2 = _StubImapClient({10: (msg1, thrid_dec), 12: (msg2, "255")})
        provider2 = ImapProvider(
            host="imap.gmail.com",
            username="owner@example.com",
            password="app-password",
            client_factory=lambda host, port: client2,
        )
        msgs_next, cursor_next = provider2.fetch_new(cursor=cursor)
        self.assertEqual(msgs_next, [])
        self.assertEqual(cursor_next, "12")
        self.assertEqual(client2.search_calls[0], (None, "UID", "13:*"))

        url = provider.thread_url(expected_hex, "win-1@windows.example")
        self.assertEqual(
            url,
            "https://mail.google.com/mail/u/0/#search/rfc822msgid:win-1%40windows.example",
        )
        self.assertEqual(provider.thread_url("t1", "imap-uid-12"), "")

    def test_imap_falls_back_cleanly_when_x_gm_thrid_absent_or_unsupported(self) -> None:
        reply_msg = _build_multipart_email(
            subject="Re: Roof Framing",
            sender="carpenter@frame.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 16:00:00 +0000",
            message_id="roof-2@frame.example",
            plain_body="Trusses arrive Monday.",
            references="<roof-root@frame.example> <roof-1@frame.example>",
        )
        standalone_msg = _build_multipart_email(
            subject="Direct Note",
            sender="solo@frame.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 17:00:00 +0000",
            message_id="solo-1@frame.example",
            plain_body="Quick check-in.",
        )

        client = _StubImapClient(
            {20: (reply_msg, None), 21: (standalone_msg, None)},
            fail_gm_thrid=True,
        )
        provider = ImapProvider(
            host="imap.gmail.com",
            username="owner@example.com",
            password="secret",
            client_factory=lambda host, port: client,
        )
        msgs, cursor = provider.fetch_new(cursor=None)
        self.assertEqual(cursor, "21")
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].thread_id, "roof-root@frame.example")
        self.assertEqual(msgs[1].thread_id, "solo-1@frame.example")
        self.assertEqual(
            client.fetch_calls,
            [("20", "(RFC822 X-GM-THRID)"), ("20", "(RFC822)"), ("21", "(RFC822)")],
        )

    def test_imap_detects_bulk_headers_and_list_unsubscribe(self) -> None:
        newsletter = _build_multipart_email(
            subject="Weekly Digest",
            sender="news@vendor.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 14:00:00 +0000",
            message_id="bulk-imap-1@vendor.example",
            plain_body="Digest content.",
            extra_headers={"List-Unsubscribe": "<https://vendor.example/unsub>"},
        )
        list_msg = _build_multipart_email(
            subject="Mailing List Post",
            sender="list@group.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 14:05:00 +0000",
            message_id="bulk-imap-2@group.example",
            plain_body="List message.",
            extra_headers={"Precedence": "list"},
        )
        auto_msg = _build_multipart_email(
            subject="Automated Receipt",
            sender="noreply@billing.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 14:10:00 +0000",
            message_id="bulk-imap-3@billing.example",
            plain_body="Auto reply.",
            extra_headers={"Auto-Submitted": "auto-generated"},
        )
        normal_msg = _build_multipart_email(
            subject="Direct Question",
            sender="client@home.example",
            to="owner@example.com",
            date="Sat, 06 Dec 2026 14:15:00 +0000",
            message_id="direct-imap-4@home.example",
            plain_body="Can we meet tomorrow?",
            extra_headers={"Auto-Submitted": "no"},
        )

        client = _StubImapClient(
            {
                30: (newsletter, None),
                31: (list_msg, None),
                32: (auto_msg, None),
                33: (normal_msg, None),
            }
        )
        provider = ImapProvider(
            host="imap.example.com",
            username="owner@example.com",
            password="secret",
            client_factory=lambda host, port: client,
        )
        msgs, _ = provider.fetch_new(cursor=None)
        self.assertEqual(len(msgs), 4)
        self.assertTrue(msgs[0].is_bulk)
        self.assertEqual(msgs[0].list_unsubscribe, "<https://vendor.example/unsub>")
        self.assertTrue(msgs[1].is_bulk)
        self.assertTrue(msgs[2].is_bulk)
        self.assertFalse(msgs[3].is_bulk)
        self.assertEqual(msgs[3].list_unsubscribe, "")


class GmailProviderTests(unittest.TestCase):
    def _make_gmail_message_payload(
        self,
        *,
        gmail_id: str,
        thread_id: str,
        subject: str,
        sender: str,
        rfc_msg_id: str,
        plain_text: str | None = None,
        html_text: str | None = None,
        label_ids: list[str] | None = None,
        extra_headers: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        if plain_text is not None:
            parts.append(
                {
                    "mimeType": "text/plain",
                    "filename": "",
                    "body": {"data": _b64url_encode(plain_text)},
                }
            )
        if html_text is not None:
            parts.append(
                {
                    "mimeType": "text/html",
                    "filename": "",
                    "body": {"data": _b64url_encode(html_text)},
                }
            )
        parts.append(
            {
                "mimeType": "text/plain",
                "filename": "spec.txt",
                "body": {"data": _b64url_encode("IGNORED ATTACHMENT")},
            }
        )
        headers_list = [
            {"name": "Message-ID", "value": f"<{rfc_msg_id}>"},
            {"name": "Subject", "value": subject},
            {"name": "From", "value": sender},
            {"name": "To", "value": "owner@example.com"},
            {"name": "Date", "value": "Sat, 06 Dec 2026 14:00:00 +0000"},
        ]
        if extra_headers:
            headers_list.extend(extra_headers)
        return {
            "id": gmail_id,
            "threadId": thread_id,
            "internalDate": "1796565600000",
            "labelIds": label_ids if label_ids is not None else ["INBOX", "UNREAD"],
            "snippet": "",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": headers_list,
                "parts": [
                    {
                        "mimeType": "multipart/alternative",
                        "parts": parts,
                    }
                ],
            },
        }

    def test_gmail_oauth_refresh_incremental_history_and_base64url_decoding(self) -> None:
        requests_log: list[tuple[str, str]] = []
        msg_payload = self._make_gmail_message_payload(
            gmail_id="gm-100",
            thread_id="18f9abc001",
            subject="Tile Grout Selection",
            sender="Designer <design@studio.example>",
            rfc_msg_id="tile-100@studio.example",
            plain_text="Let's go with warm gray grout.",
            html_text="<p>Warm gray grout HTML</p>",
        )

        def stub_urlopen(req: Any, timeout: int = 30) -> _StubHttpResponse:
            del timeout
            requests_log.append((req.get_method(), req.full_url))
            if "oauth2.googleapis.com/token" in req.full_url:
                body = urllib.parse.parse_qs(req.data.decode("utf-8"))
                self.assertEqual(body["grant_type"], ["refresh_token"])
                self.assertEqual(body["client_id"], ["cid-1"])
                return _StubHttpResponse({"access_token": "tok-fresh", "expires_in": 3600})

            self.assertEqual(req.headers.get("Authorization"), "Bearer tok-fresh")
            parsed = urllib.parse.urlparse(req.full_url)
            if parsed.path.endswith("/profile"):
                return _StubHttpResponse({"emailAddress": "owner@example.com", "historyId": "500"})
            if parsed.path.endswith("/history"):
                qs = urllib.parse.parse_qs(parsed.query)
                self.assertEqual(qs["startHistoryId"], ["450"])
                return _StubHttpResponse(
                    {
                        "historyId": "512",
                        "history": [
                            {"messagesAdded": [{"message": {"id": "gm-100"}}]},
                            {"messagesAdded": [{"message": {"id": "gm-100"}}]},
                        ],
                    }
                )
            if parsed.path.endswith("/messages/gm-100"):
                return _StubHttpResponse(msg_payload)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "gmail-token.json"
            token_file.write_text(
                json.dumps(
                    {
                        "client_id": "cid-1",
                        "client_secret": "csec-1",
                        "refresh_token": "rtok-1",
                    }
                ),
                encoding="utf-8",
            )
            provider = GmailProvider(token_path=token_file, urlopen=stub_urlopen)
            msgs, next_cursor = provider.fetch_new(cursor="450", lookback_days=14)

        self.assertEqual(next_cursor, "512")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].thread_id, "18f9abc001")
        self.assertEqual(msgs[0].message_id, "tile-100@studio.example")
        self.assertEqual(msgs[0].from_email, "design@studio.example")
        self.assertEqual(msgs[0].body_text, "Let's go with warm gray grout.")
        self.assertNotIn("IGNORED ATTACHMENT", msgs[0].body_text)
        self.assertEqual(
            provider.thread_url("18f9abc001"),
            "https://mail.google.com/mail/u/0/#all/18f9abc001",
        )
        token_calls = [u for _, u in requests_log if "oauth2.googleapis.com/token" in u]
        self.assertEqual(len(token_calls), 1)

    def test_gmail_404_expired_history_falls_back_to_recent_search(self) -> None:
        html_msg = self._make_gmail_message_payload(
            gmail_id="gm-200",
            thread_id="18f9xyz999",
            subject="HTML Permit Notice",
            sender="permits@city.gov",
            rfc_msg_id="permit-200@city.gov",
            html_text="<html><body><p>Inspection scheduled for <b>Tuesday</b>.</p></body></html>",
        )
        saw_messages_list = False

        def stub_urlopen(req: Any, timeout: int = 30) -> _StubHttpResponse:
            nonlocal saw_messages_list
            del timeout
            parsed = urllib.parse.urlparse(req.full_url)
            if parsed.path.endswith("/profile"):
                return _StubHttpResponse({"historyId": "900"})
            if parsed.path.endswith("/history"):
                err = urllib.error.HTTPError(
                    req.full_url,
                    404,
                    "Not Found",
                    hdrs=email.message.Message(),
                    fp=io.BytesIO(b'{"error":{"code":404}}'),
                )
                self.addCleanup(err.close)
                raise err
            if parsed.path.endswith("/messages"):
                saw_messages_list = True
                qs = urllib.parse.parse_qs(parsed.query)
                self.assertIn("newer_than:7d", qs["q"][0])
                return _StubHttpResponse({"messages": [{"id": "gm-200"}]})
            if parsed.path.endswith("/messages/gm-200"):
                return _StubHttpResponse(html_msg)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        provider = GmailProvider(access_token="already-valid", urlopen=stub_urlopen)
        msgs, next_cursor = provider.fetch_new(cursor="100", lookback_days=7)

        self.assertTrue(saw_messages_list)
        self.assertEqual(next_cursor, "900")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].thread_id, "18f9xyz999")
        self.assertIn("Inspection scheduled for Tuesday.", msgs[0].body_text)

    def test_gmail_propagates_non_404_http_errors(self) -> None:
        def stub_urlopen(req: Any, timeout: int = 30) -> _StubHttpResponse:
            del timeout
            parsed = urllib.parse.urlparse(req.full_url)
            if parsed.path.endswith("/profile"):
                return _StubHttpResponse({"historyId": "900"})
            if parsed.path.endswith("/history"):
                err = urllib.error.HTTPError(
                    req.full_url,
                    500,
                    "Internal Server Error",
                    hdrs=email.message.Message(),
                    fp=io.BytesIO(b'{"error":{"code":500}}'),
                )
                self.addCleanup(err.close)
                raise err
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        provider = GmailProvider(access_token="already-valid", urlopen=stub_urlopen)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider.fetch_new(cursor="100")
        self.assertEqual(ctx.exception.code, 500)

    def test_gmail_detects_bulk_from_labels_and_headers(self) -> None:
        promo_msg = self._make_gmail_message_payload(
            gmail_id="gm-promo",
            thread_id="thr-promo",
            subject="Big Sale",
            sender="deals@shop.example",
            rfc_msg_id="promo@shop.example",
            plain_text="Save 30% today.",
            label_ids=["INBOX", "CATEGORY_PROMOTIONS"],
        )
        unsub_msg = self._make_gmail_message_payload(
            gmail_id="gm-unsub",
            thread_id="thr-unsub",
            subject="Monthly Update",
            sender="news@updates.example",
            rfc_msg_id="unsub@updates.example",
            plain_text="Newsletter.",
            extra_headers=[{"name": "List-Unsubscribe", "value": "<mailto:unsub@updates.example>"}],
        )
        direct_msg = self._make_gmail_message_payload(
            gmail_id="gm-direct",
            thread_id="thr-direct",
            subject="Project Schedule",
            sender="pm@client.example",
            rfc_msg_id="direct@client.example",
            plain_text="Looks good.",
        )

        payload_by_id = {
            "gm-promo": promo_msg,
            "gm-unsub": unsub_msg,
            "gm-direct": direct_msg,
        }

        def stub_urlopen(req: Any, timeout: int = 30) -> _StubHttpResponse:
            del timeout
            parsed = urllib.parse.urlparse(req.full_url)
            if parsed.path.endswith("/profile"):
                return _StubHttpResponse({"historyId": "950"})
            if parsed.path.endswith("/messages"):
                return _StubHttpResponse(
                    {"messages": [{"id": "gm-promo"}, {"id": "gm-unsub"}, {"id": "gm-direct"}]}
                )
            for mid, pl in payload_by_id.items():
                if parsed.path.endswith(f"/messages/{mid}"):
                    return _StubHttpResponse(pl)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        provider = GmailProvider(access_token="valid-tok", urlopen=stub_urlopen)
        msgs, _ = provider.fetch_new(cursor=None)
        self.assertEqual(len(msgs), 3)
        self.assertTrue(msgs[0].is_bulk)
        self.assertEqual(msgs[0].list_unsubscribe, "")
        self.assertTrue(msgs[1].is_bulk)
        self.assertEqual(msgs[1].list_unsubscribe, "<mailto:unsub@updates.example>")
        self.assertFalse(msgs[2].is_bulk)


class GoogleWorkspaceMcpProviderTests(unittest.TestCase):
    def _sse_body(self, *events: dict[str, Any]) -> str:
        chunks = [f"event: message\ndata: {json.dumps(ev)}\n\n" for ev in events]
        return "".join(chunks)

    def test_mcp_sse_and_json_handshake_search_batch_thread_join_and_body_splitting(self) -> None:
        seen_requests: list[tuple[dict[str, str], dict[str, Any]]] = []

        search_text = (
            "Found 2 messages matching query:\n\n"
            "  1. Message ID: 1a24dab9edf54e24\n"
            "     Web Link: https://mail.google.com/mail/u/0/#all/1a24dab9edf54e24\n"
            "     Thread ID: thr-alpha-01\n"
            "     Thread Link: https://mail.google.com/mail/u/0/#all/thr-alpha-01\n"
            "  2. Message ID: 1a24dab9edf54e25\n"
            "     Web Link: https://mail.google.com/mail/u/0/#all/1a24dab9edf54e25\n"
            "     Thread ID: thr-beta-02\n"
            "     Thread Link: https://mail.google.com/mail/u/0/#all/thr-beta-02\n"
        )
        batch_text = (
            "Retrieved 2 messages:\n\n"
            "Message ID: 1a24dab9edf54e24\n"
            "Subject: Cabinet Draw Request\n"
            "From: Maya Carpenter <maya@millwork.example>\n"
            "Date: Sat, 06 Dec 2026 09:00:00 -0500\n"
            "Message-ID: <draw-101@millwork.example>\n"
            "To: Owner <owner@example.com>, pm@example.com\n"
            "Cc: ap@example.com\n"
            "Web Link: https://mail.google.com/mail/u/0/#all/1a24dab9edf54e24\n\n"
            "--- BODY ---\n"
            "Please approve the cabinet deposit.\n"
            "---\n"
            "Maya Carpenter\n"
            "---\n\n"
            "Message ID: 1a24dab9edf54e25\n"
            "Subject: Permit Status Update\n"
            "From: permits@city.gov\n"
            "Date: Sat, 06 Dec 2026 16:30:00 +0000\n"
            "To: owner@example.com\n"
            "Web Link: https://mail.google.com/mail/u/0/#all/1a24dab9edf54e25\n\n"
            "--- BODY ---\n"
            "<html><style>p{color:blue}</style><body><p>Inspection <b>passed</b>.</p></body></html>\n"
            "---\n"
        )

        def stub_urlopen(req: Any, timeout: int = 60) -> _StubHttpResponse:
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_requests.append((hdrs, body))
            method = body.get("method")

            if method == "initialize":
                self.assertEqual(hdrs.get("content-type"), "application/json")
                self.assertIn("text/event-stream", hdrs.get("accept", ""))
                sse = self._sse_body(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                    }
                )
                return _StubHttpResponse(
                    sse,
                    headers={
                        "Content-Type": "text/event-stream",
                        "Mcp-Session-Id": "sess-xyz-99",
                    },
                )

            if method == "notifications/initialized":
                self.assertEqual(hdrs.get("mcp-session-id"), "sess-xyz-99")
                return _StubHttpResponse(b"", headers={"Content-Type": "application/json"})

            if method == "tools/call":
                self.assertEqual(hdrs.get("mcp-session-id"), "sess-xyz-99")
                tool_name = body["params"]["name"]
                tool_args = body["params"]["arguments"]
                if tool_name == "search_gmail_messages":
                    self.assertEqual(tool_args["user_google_email"], "owner@example.com")
                    self.assertEqual(tool_args["query"], "newer_than:7d label:inbox")
                    self.assertEqual(tool_args["page_size"], 50)
                    sse = self._sse_body(
                        {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}},
                        {
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {"content": [{"type": "text", "text": search_text}]},
                        },
                    )
                    return _StubHttpResponse(sse, headers={"Content-Type": "text/event-stream; charset=utf-8"})

                if tool_name == "get_gmail_messages_content_batch":
                    self.assertEqual(
                        tool_args["message_ids"],
                        ["1a24dab9edf54e24", "1a24dab9edf54e25"],
                    )
                    self.assertEqual(tool_args["format"], "full")
                    self.assertEqual(tool_args["body_format"], "text")
                    return _StubHttpResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {"content": [{"type": "text", "text": batch_text}]},
                        },
                        headers={"Content-Type": "application/json"},
                    )

            raise AssertionError(f"Unexpected MCP call: {body}")

        provider = GoogleWorkspaceMcpProvider(
            user_google_email="owner@example.com",
            query="label:inbox",
            urlopen=stub_urlopen,
        )
        msgs, next_cursor = provider.fetch_new(cursor=None, lookback_days=7)

        self.assertEqual(len(seen_requests), 4)
        self.assertEqual(len(msgs), 2)

        first, second = msgs
        self.assertEqual(first.message_id, "draw-101@millwork.example")
        self.assertEqual(first.thread_id, "thr-alpha-01")
        self.assertEqual(first.sent_at, "2026-12-06T14:00:00Z")
        self.assertEqual(first.from_email, "maya@millwork.example")
        self.assertEqual(first.from_name, "Maya Carpenter")
        self.assertEqual(first.to_addrs, ("owner@example.com", "pm@example.com"))
        self.assertEqual(first.cc_addrs, ("ap@example.com",))
        self.assertEqual(
            first.body_text,
            "Please approve the cabinet deposit.\n---\nMaya Carpenter",
        )

        self.assertEqual(second.message_id, "1a24dab9edf54e25")
        self.assertEqual(second.thread_id, "thr-beta-02")
        self.assertEqual(second.sent_at, "2026-12-06T16:30:00Z")
        self.assertEqual(second.body_text, "Inspection passed.")
        self.assertNotIn("color:blue", second.body_text)

        self.assertEqual(next_cursor, "1796574600")
        self.assertEqual(
            provider.thread_url("thr-alpha-01"),
            "https://mail.google.com/mail/u/0/#all/thr-alpha-01",
        )

    def test_mcp_incremental_cursor_overlap_pagination_and_empty_results(self) -> None:
        search_queries: list[dict[str, Any]] = []
        batch_calls: list[list[str]] = []

        def stub_urlopen(req: Any, timeout: int = 60) -> _StubHttpResponse:
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            method = body.get("method")
            if method == "initialize":
                return _StubHttpResponse(
                    {"jsonrpc": "2.0", "id": body["id"], "result": {}},
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "s-2"},
                )
            if method == "notifications/initialized":
                return _StubHttpResponse(b"")

            tool_name = body["params"]["name"]
            args = body["params"]["arguments"]
            if tool_name == "search_gmail_messages":
                search_queries.append(args)
                if args["query"].startswith("after:1796574300") and "page_token" not in args:
                    text = (
                        "  1. Message ID: m1\n"
                        "     Thread ID: t1\n"
                        "More results available. Use page_token='tok-page-2' to continue.\n"
                    )
                elif args.get("page_token") == "tok-page-2":
                    text = (
                        "  1. Message ID: m2\n"
                        "     Thread ID: t2\n"
                        "  2. Message ID: m3\n"
                        "     Thread ID: t3\n"
                        'Next page: page_token="tok-page-3"\n'
                    )
                else:
                    text = "No messages found matching query."
                return _StubHttpResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": text}]},
                    },
                    headers={"Content-Type": "application/json"},
                )

            if tool_name == "get_gmail_messages_content_batch":
                batch_calls.append(list(args["message_ids"]))
                text = (
                    "Retrieved 2 messages:\n\n"
                    "Message ID: m1\n"
                    "Subject: Overlap Old\n"
                    "From: a@example.com\n"
                    "Date: Sat, 06 Dec 2026 16:28:00 +0000\n\n"
                    "--- BODY ---\n"
                    "Already seen.\n"
                    "---\n\n"
                    "Message ID: m2\n"
                    "Subject: Brand New\n"
                    "From: b@example.com\n"
                    "Date: Sat, 06 Dec 2026 17:00:00 +0000\n\n"
                    "--- BODY ---\n"
                    "New arrival.\n"
                )
                return _StubHttpResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": text}]},
                    },
                    headers={"Content-Type": "application/json"},
                )

            raise AssertionError(f"Unexpected call: {body}")

        provider = GoogleWorkspaceMcpProvider(
            user_google_email="owner@example.com",
            max_messages=2,
            urlopen=stub_urlopen,
        )
        msgs, next_cursor = provider.fetch_new(cursor="1796574600", lookback_days=14)
        self.assertEqual(len(search_queries), 2)
        self.assertEqual(search_queries[0]["query"], "after:1796574300")
        self.assertEqual(search_queries[0]["page_size"], 2)
        self.assertEqual(search_queries[1]["page_token"], "tok-page-2")
        self.assertEqual(batch_calls, [["m1", "m2"]])
        self.assertEqual(len(msgs), 2)
        self.assertEqual(next_cursor, "1796576400")

        empty_msgs, preserved_cursor = provider.fetch_new(cursor=next_cursor, lookback_days=14)
        self.assertEqual(empty_msgs, [])
        self.assertEqual(preserved_cursor, "1796576400")
        self.assertEqual(len(batch_calls), 1)

    def test_mcp_batch_chunking_over_25_iso_cursor_and_initial_empty(self) -> None:
        batch_sizes: list[int] = []
        observed_queries: list[str] = []

        def stub_urlopen(req: Any, timeout: int = 60) -> _StubHttpResponse:
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            method = body.get("method")
            if method == "initialize":
                return _StubHttpResponse(
                    {"jsonrpc": "2.0", "id": body["id"], "result": {}},
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "s-3"},
                )
            if method == "notifications/initialized":
                return _StubHttpResponse(b"")

            tool_name = body["params"]["name"]
            args = body["params"]["arguments"]
            if tool_name == "search_gmail_messages":
                observed_queries.append(args["query"])
                if args["query"].startswith("newer_than:"):
                    return _StubHttpResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {"content": [{"type": "text", "text": "No messages found."}]},
                        }
                    )
                lines = ["Found 27 messages:"]
                for i in range(27):
                    lines.append(f"  {i + 1}. Message ID: gm-{i:02d}")
                    if i < 26:
                        lines.append(f"     Thread ID: thr-{i:02d}")
                return _StubHttpResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": "\n".join(lines)}]},
                    }
                )

            if tool_name == "get_gmail_messages_content_batch":
                ids = list(args["message_ids"])
                batch_sizes.append(len(ids))
                blocks = [
                    (
                        f"Message ID: {mid}\n"
                        f"Subject: Item {mid}\n"
                        f"From: sender@example.com\n"
                        f"Date: Sat, 06 Dec 2026 14:00:00 +0000\n\n"
                        f"--- BODY ---\n"
                        f"Body for {mid}"
                    )
                    for mid in ids
                ]
                text = f"Retrieved {len(ids)} messages:\n\n" + "\n---\n\n".join(blocks)
                return _StubHttpResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": text}]},
                    }
                )

            raise AssertionError(f"Unexpected call: {body}")

        provider = GoogleWorkspaceMcpProvider(
            user_google_email="owner@example.com",
            max_messages=100,
            urlopen=stub_urlopen,
        )
        msgs_empty, cursor_empty = provider.fetch_new(cursor=None, lookback_days=3)
        self.assertEqual(msgs_empty, [])
        self.assertIsNone(cursor_empty)
        self.assertEqual(observed_queries[0], "newer_than:3d")

        msgs, next_cursor = provider.fetch_new(cursor="2026-12-06T14:00:00Z", lookback_days=3)
        self.assertEqual(observed_queries[1], "after:1796565300")
        self.assertEqual(batch_sizes, [25, 2])
        self.assertEqual(len(msgs), 27)
        self.assertEqual(msgs[0].thread_id, "thr-00")
        self.assertEqual(msgs[26].thread_id, "gm-26")
        self.assertEqual(next_cursor, "1796565600")

    def test_mcp_vault_config_factory_and_cli_flags(self) -> None:
        cfg = VaultConfig.from_dict(
            {
                "provider": "google-workspace-mcp",
                "mailbox_email": "owner@example.com",
                "mcp_url": "http://127.0.0.1:9999/mcp",
                "max_messages": 25,
                "gmail_query": "-category:promotions",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            provider = build_provider(Path(tmp), cfg)
        self.assertIsInstance(provider, GoogleWorkspaceMcpProvider)
        assert isinstance(provider, GoogleWorkspaceMcpProvider)
        self.assertEqual(provider.user_google_email, "owner@example.com")
        self.assertEqual(provider.mcp_url, "http://127.0.0.1:9999/mcp")
        self.assertEqual(provider.max_messages, 25)
        self.assertEqual(provider.query, "-category:promotions")

        parser = build_parser()
        init_args = parser.parse_args(
            [
                "init",
                "--provider",
                "google-workspace-mcp",
                "--mailbox",
                "owner@example.com",
                "--mcp-url",
                "http://127.0.0.1:8765/mcp",
                "--max-messages",
                "40",
            ]
        )
        self.assertEqual(init_args.provider, "google-workspace-mcp")
        self.assertEqual(init_args.mcp_url, "http://127.0.0.1:8765/mcp")
        self.assertEqual(init_args.max_messages, 40)

        sync_args = parser.parse_args(
            [
                "sync",
                "--provider",
                "google-workspace-mcp",
                "--mcp-url",
                "http://127.0.0.1:8766/mcp",
                "--max-messages",
                "15",
            ]
        )
        self.assertEqual(sync_args.provider, "google-workspace-mcp")
        self.assertEqual(sync_args.mcp_url, "http://127.0.0.1:8766/mcp")
        self.assertEqual(sync_args.max_messages, 15)

    def test_mcp_github_message_id_in_body_never_splits_into_phantom_untitled(self) -> None:
        search_text = (
            "Found 2 messages matching query:\n\n"
            "  1. Message ID: 1a24dab9edf54e24\n"
            "     Thread ID: thr-gh-154\n"
            "  2. Message ID: 1a24dab9edf54e25\n"
            "     Thread ID: thr-followup-02\n"
        )
        batch_text = (
            "Retrieved 2 messages:\n\n"
            "Message ID: 1a24dab9edf54e24\n"
            "Subject: [org/repo] Fix parser edge case (PR #154)\n"
            "From: notifications@github.com\n"
            "Date: Sat, 06 Dec 2026 14:00:00 +0000\n"
            "List-Unsubscribe: <https://github.com/notifications/unsubscribe/abc123>\n"
            "Precedence: list\n"
            "To: dev@example.com\n\n"
            "--- BODY ---\n"
            "Merged #154 into main.\n\n"
            "-- \n"
            "Reply to this email directly or view it on GitHub.\n"
            "Message ID: <org/repo/pull/154/c7448390942@github.com>\n"
            "---\n\n"
            "Message ID: 1a24dab9edf54e25\n"
            "Subject: Real Follow-up Email\n"
            "From: colleague@example.com\n"
            "Date: Sat, 06 Dec 2026 15:00:00 +0000\n"
            "To: dev@example.com\n\n"
            "--- BODY ---\n"
            "Looks great!\n"
            "---\n"
        )

        def stub_urlopen(req: Any, timeout: int = 60) -> _StubHttpResponse:
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            method = body.get("method")
            if method == "initialize":
                return _StubHttpResponse(
                    {"jsonrpc": "2.0", "id": body["id"], "result": {}},
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "s-gh"},
                )
            if method == "notifications/initialized":
                return _StubHttpResponse(b"")
            tool_name = body["params"]["name"]
            text = search_text if tool_name == "search_gmail_messages" else batch_text
            return _StubHttpResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": text}]},
                },
                headers={"Content-Type": "application/json"},
            )

        provider = GoogleWorkspaceMcpProvider(
            user_google_email="dev@example.com",
            urlopen=stub_urlopen,
        )
        msgs, _ = provider.fetch_new(cursor=None, lookback_days=7)

        # Exactly 2 real messages; NO phantom untitled message from GitHub's footer line.
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].thread_id, "thr-gh-154")
        self.assertEqual(msgs[0].subject, "[org/repo] Fix parser edge case (PR #154)")
        self.assertEqual(msgs[0].sent_at, "2026-12-06T14:00:00Z")
        self.assertIn(
            "Message ID: <org/repo/pull/154/c7448390942@github.com>",
            msgs[0].body_text,
        )
        self.assertTrue(msgs[0].is_bulk)
        self.assertEqual(
            msgs[0].list_unsubscribe,
            "<https://github.com/notifications/unsubscribe/abc123>",
        )

        self.assertEqual(msgs[1].thread_id, "thr-followup-02")
        self.assertEqual(msgs[1].subject, "Real Follow-up Email")
        self.assertFalse(msgs[1].is_bulk)

        # Fallback mode (empty expected_ids) also refuses angle-bracketed / path-like IDs in body text.
        fallback_msgs, _ = _parse_batch_messages(batch_text, {}, expected_ids=set())
        self.assertEqual(len(fallback_msgs), 2)
        self.assertIn(
            "Message ID: <org/repo/pull/154/c7448390942@github.com>",
            fallback_msgs[0].body_text,
        )

    def test_mcp_and_helper_bulk_detection_signals(self) -> None:
        batch_text = (
            "Message ID: m-promo\n"
            "Subject: Flash Deal\n"
            "From: deals@retail.example\n"
            "Date: Sat, 06 Dec 2026 10:00:00 +0000\n"
            "Labels: INBOX, CATEGORY_PROMOTIONS\n\n"
            "--- BODY ---\n"
            "50% off!\n"
            "---\n\n"
            "Message ID: m-bulk\n"
            "Subject: Status Digest\n"
            "From: digest@service.example\n"
            "Date: Sat, 06 Dec 2026 11:00:00 +0000\n"
            "Precedence: Bulk\n\n"
            "--- BODY ---\n"
            "Weekly stats.\n"
        )
        msgs, _ = _parse_batch_messages(
            batch_text,
            {"m-promo": "t-promo", "m-bulk": "t-bulk"},
            expected_ids={"m-promo", "m-bulk"},
        )
        self.assertEqual(len(msgs), 2)
        self.assertTrue(msgs[0].is_bulk)
        self.assertIn("CATEGORY_PROMOTIONS", msgs[0].labels)
        self.assertTrue(msgs[1].is_bulk)

        self.assertEqual(detect_bulk_message({"Auto-Submitted": "no"}, ()), (False, ""))
        self.assertEqual(detect_bulk_message({"Auto-Submitted": "auto-replied"}, ()), (True, ""))
        self.assertEqual(detect_bulk_message({}, ("CATEGORY_SOCIAL",)), (True, ""))
        self.assertEqual(detect_bulk_message({}, ("CATEGORY_FORUMS",)), (True, ""))


if __name__ == "__main__":
    unittest.main()
