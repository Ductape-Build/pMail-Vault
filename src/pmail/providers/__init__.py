from __future__ import annotations

from pmail.providers.base import MailProvider, html_to_text, looks_like_html, make_snippet
from pmail.providers.fixture import FixtureProvider
from pmail.providers.gmail import GmailProvider
from pmail.providers.gworkspace_mcp import GoogleWorkspaceMcpProvider
from pmail.providers.imap import ImapProvider

__all__ = [
    "FixtureProvider",
    "GmailProvider",
    "GoogleWorkspaceMcpProvider",
    "ImapProvider",
    "MailProvider",
    "html_to_text",
    "looks_like_html",
    "make_snippet",
]
