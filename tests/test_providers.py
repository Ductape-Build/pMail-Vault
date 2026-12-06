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

from pmail.providers.base import html_to_text
from pmail.providers.gmail import GmailProvider
from pmail.providers.imap import ImapProvider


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
    def __init__(self, payload: dict[str, Any]) -> None:
        self._bytes = json.dumps(payload).encode("utf-8")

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
        return {
            "id": gmail_id,
            "threadId": thread_id,
            "internalDate": "1796565600000",
            "labelIds": ["INBOX", "UNREAD"],
            "snippet": "",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "Message-ID", "value": f"<{rfc_msg_id}>"},
                    {"name": "Subject", "value": subject},
                    {"name": "From", "value": sender},
                    {"name": "To", "value": "owner@example.com"},
                    {"name": "Date", "value": "Sat, 06 Dec 2026 14:00:00 +0000"},
                ],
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


if __name__ == "__main__":
    unittest.main()
