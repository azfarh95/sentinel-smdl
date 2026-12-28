"""Regression tests for optional downloader authentication cookies."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from starlette.exceptions import HTTPException

from app.downloader import _resolve_cookies
from app.main import _is_private_gateway, internal_reload_env


class ResolveCookiesTests(TestCase):
    def test_returns_none_when_optional_cookie_file_cannot_be_accessed(self):
        """Public downloads must proceed without an optional unreadable cookie file."""
        with patch.object(Path, "exists", side_effect=PermissionError("access denied")):
            self.assertIsNone(_resolve_cookies("https://www.instagram.com/reel/example/"))

    def test_returns_none_when_cookie_file_cannot_be_opened_read_write(self):
        """yt-dlp needs a read-write cookie jar, not merely a readable file."""
        with TemporaryDirectory() as cookie_dir:
            cookie_path = Path(cookie_dir) / "instagram.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with patch("app.downloader.COOKIES_DIR", cookie_dir):
                with patch.object(Path, "open", side_effect=PermissionError("access denied")):
                    self.assertIsNone(_resolve_cookies("https://www.instagram.com/reel/example/"))

    def test_returns_path_when_optional_cookie_file_is_readable(self):
        with TemporaryDirectory() as cookie_dir:
            cookie_path = Path(cookie_dir) / "instagram.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with patch("app.downloader.COOKIES_DIR", cookie_dir):
                self.assertEqual(
                    _resolve_cookies("https://www.instagram.com/reel/example/"),
                    str(cookie_path),
                )


# ── /internal/reload-env address gate ───────────────────────────────────────
# The CI gate runs this file by name, so these regression tests live here
# rather than in a separate module that the pytest command would never load.

class ReloadEnvGatewayTests(TestCase):
    def test_helper_accepts_loopback_and_private_ipv4(self):
        for host in (
            "127.0.0.1",
            "::1",
            "10.0.0.1",
            "172.16.0.1",
            "172.20.5.4",
            "172.31.255.254",
            "192.168.0.1",
            "192.168.32.1",
        ):
            with self.subTest(host=host):
                self.assertTrue(_is_private_gateway(host))

    def test_helper_refuses_public_and_invalid_addresses(self):
        for host in (
            "8.8.8.8",
            "172.15.0.1",
            "172.32.0.1",
            "172.200.1.1",
            "100.64.0.6",
            "192.169.0.1",
            "",
            "localhost",
            "not-an-ip",
        ):
            with self.subTest(host=host):
                self.assertFalse(_is_private_gateway(host))

    def test_private_gateway_without_token_is_refused_with_401(self):
        with patch.dict(os.environ, {"INTERNAL_RELOAD_TOKEN": "expected-token"}):
            for host in ("192.168.32.1", "10.1.2.3", "172.20.0.1"):
                with self.subTest(host=host):
                    with self.assertRaises(HTTPException) as caught:
                        asyncio.run(internal_reload_env(_FakeRequest(host)))
                    self.assertEqual(caught.exception.status_code, 401)

    def test_public_address_is_refused_before_the_token_check(self):
        with (
            patch.dict(os.environ, {"INTERNAL_RELOAD_TOKEN": "expected-token"}),
            self.assertRaises(HTTPException) as caught,
        ):
            asyncio.run(internal_reload_env(_FakeRequest("8.8.8.8")))
        self.assertEqual(caught.exception.status_code, 403)


class _FakeRequest:
    def __init__(self, host: str):
        self.client = SimpleNamespace(host=host)
        self.headers: dict[str, str] = {}
