"""Regression tests for optional downloader authentication cookies."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from starlette.exceptions import HTTPException

from app import downloader, ig_embed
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


# ── public posts first, stored login second ─────────────────────────────────

IG = "https://www.instagram.com/p/AbC_1-x/"
CDN = "https://scontent-x.cdninstagram.com/v/"


def _embed(media: dict) -> str:
    return '"isSidecar":true,"contextJSON":' + json.dumps(json.dumps({"gql_data": {"shortcode_media": media}}))


class NoLoginFirstTests(TestCase):
    def _download(self, results, cookie):
        tried = []

        async def once(url, media_type, temp, quality, out_dir, cookiepath):
            tried.append(cookiepath)
            return results[len(tried) - 1]

        with (
            TemporaryDirectory() as tmp,
            patch.object(downloader, "TEMP_DIR", tmp),
            patch.object(downloader, "_download_once", once),
            patch.object(downloader, "_resolve_cookies", return_value=cookie),
        ):
            return asyncio.run(downloader.download(IG, is_owner=False)), tried

    def test_public_post_never_uses_the_login(self):
        result, tried = self._download([{"files": ["a"]}], "/cookies/instagram.txt")
        self.assertEqual((result, tried), ({"files": ["a"]}, [None]))

    def test_login_is_the_second_try(self):
        result, tried = self._download([{"error": "login"}, {"files": ["a"]}], "/cookies/instagram.txt")
        self.assertEqual((result, tried), ({"files": ["a"]}, [None, "/cookies/instagram.txt"]))

    def test_without_a_stored_login_the_first_error_is_returned(self):
        result, tried = self._download([{"error": "login"}], None)
        self.assertEqual((result, tried), ({"error": "login"}, [None]))

    def test_instagram_photos_use_the_embed_page_only_without_a_login(self):
        with (
            patch.object(ig_embed, "download", return_value=["embed"]),
            patch.object(downloader, "_gallery_dl_run", return_value=["gallery"]),
        ):
            self.assertEqual(downloader._photos("d", IG, None), ["embed"])
            self.assertEqual(downloader._photos("d", IG, "c.txt"), ["gallery"])
            self.assertEqual(downloader._photos("d", "https://x.com/a/status/1", None), ["gallery"])


class PhotoPostTests(TestCase):
    def test_photo_posts_that_yt_dlp_rejects_are_photos(self):
        for url, msg in (
            ("https://x.com/a/status/1", "[twitter] 1: No video could be found in this tweet"),
            ("https://www.tiktok.com/@a/photo/1", "Unsupported URL: https://www.tiktok.com/@a/photo/1"),
        ):
            with self.subTest(url=url), patch.object(downloader.yt_dlp, "YoutubeDL") as ydl:
                ydl.return_value.__enter__.return_value.extract_info.side_effect = (
                    downloader.yt_dlp.utils.DownloadError(msg)
                )
                info = asyncio.run(downloader._identify_once(url, None))
                self.assertEqual(info.get("media_type"), "photo")


class GalleryDlFilesTests(TestCase):
    def test_only_its_own_files_are_returned(self):
        with TemporaryDirectory() as tmp:
            new, old = Path(tmp, "new.jpg"), Path(tmp, "old.jpg")

            def run(*_args, **_kwargs):
                for f in (new, old, Path(tmp, "from-another-download.jpg")):
                    f.touch()
                return SimpleNamespace(stdout=f"{new}\n# {old}\n", stderr="")

            with patch.object(downloader.subprocess, "run", run):
                self.assertEqual(downloader._gallery_dl_run(tmp, "u", None), [str(new), str(old)])


class InstagramEmbedTests(TestCase):
    def test_shortcode(self):
        for url in (IG, "https://instagram.com/reel/AbC_1-x", "https://www.instagram.com/some.user/p/AbC_1-x/?x=1"):
            self.assertEqual(ig_embed.shortcode(url), "AbC_1-x")
        self.assertIsNone(ig_embed.shortcode("https://www.instagram.com/some.user/"))
        self.assertIsNone(ig_embed.shortcode("https://evil.example/?u=https://www.instagram.com/p/AbC/"))

    def test_album_keeps_every_picture_and_video(self):
        nodes = [
            {"display_url": CDN + "1.jpg"},
            {"is_video": True, "display_url": CDN + "cover.jpg", "video_url": CDN + "2.mp4"},
        ]
        page = _embed({"owner": {"username": "me"}, "edge_sidecar_to_children": {"edges": [{"node": n} for n in nodes]}})
        self.assertEqual(
            ig_embed.parse(page), {"uploader": "me", "items": [CDN + "1.jpg", CDN + "2.mp4"], "sure": True}
        )

    def test_part_of_an_album_is_an_error_not_a_result(self):
        for page in (
            _embed({"is_video": True, "display_url": CDN + "cover.jpg"}),
            '"isSidecar":true,"contextJSON":null <img class="EmbeddedMediaImage" src="' + CDN + '1.jpg">',
            "<html>login</html>",
        ):
            with self.subTest(page=page[:40]), self.assertRaises(ValueError):
                ig_embed.parse(page)

    def test_single_picture_page(self):
        page = '<img class="EmbeddedMediaImage" alt="Instagram post shared by &#064;me" src="' + CDN + '1.jpg?a=1&amp;b=2">'
        self.assertEqual(ig_embed.parse(page), {"uploader": "me", "items": [CDN + "1.jpg?a=1&b=2"], "sure": False})

    def test_download_refuses_other_hosts(self):
        post = {"uploader": "me", "items": ["https://127.0.0.1/x.jpg"], "sure": True}
        with (
            TemporaryDirectory() as tmp,
            patch.object(ig_embed, "look_up", return_value=post),
            patch.object(ig_embed, "_get") as get,
            self.assertRaises(ValueError),
        ):
            ig_embed.download(IG, tmp)
        get.assert_not_called()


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
