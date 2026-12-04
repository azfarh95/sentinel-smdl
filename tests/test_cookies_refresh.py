"""Tests for scripts/cookies_refresh.py.

The script lives outside the app package and is run as a file, so it is loaded
by path. Everything covered here is pure or takes an injectable directory - no
browser, no cookie store, no network.

The first test is the important one: a logged-out Comet still hands out
csrftoken and ct0, so a guard that accepts "any" of the session cookies would
let an anonymous jar overwrite a working auth file on this box and on 260.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cookies_refresh.py"
_spec = importlib.util.spec_from_file_location("cookies_refresh_under_test", _SCRIPT)
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

FUTURE = int(time.time()) + 90 * 86400

_TMP = None
_GUARDS = []


def setUpModule():
    """Belt and braces: no test in this file may touch the real cookie mirror,
    the real import file or the real log, even if it forgets to patch."""
    global _TMP
    _TMP = TemporaryDirectory()
    for attr, sub in (("SMDL_COOKIES_DIR", "cookies"),
                      ("IMPORT_FILE", "scrawler-import.txt"),
                      ("LOG_PATH", "cookies_refresh.log")):
        p = patch.object(cr, attr, os.path.join(_TMP.name, sub))
        p.start()
        _GUARDS.append(p)


def tearDownModule():
    for p in _GUARDS:
        p.stop()
    if _TMP is not None:
        _TMP.cleanup()


def row(name, value="v", host=".instagram.com", expires=FUTURE, path="/", secure=True):
    return (host, name, value, path, expires, secure)


class EssentialsGuardTests(TestCase):
    """A jar proves a session only when EVERY login-only cookie is there."""

    def test_instagram_anonymous_csrf_jar_is_rejected(self):
        # This is exactly what a logged-out Comet holds.
        self.assertFalse(cr.essentials_ok("instagram", [row("csrftoken")]))

    def test_instagram_partial_session_is_rejected(self):
        self.assertFalse(cr.essentials_ok("instagram", [row("sessionid")]))

    def test_instagram_full_session_is_accepted(self):
        rows = [row("csrftoken"), row("sessionid"), row("ds_user_id")]
        self.assertTrue(cr.essentials_ok("instagram", rows))

    def test_twitter_ct0_alone_proves_nothing(self):
        # X sets ct0 for logged-out visitors.
        self.assertFalse(cr.essentials_ok("twitter", [row("ct0", host=".x.com")]))
        self.assertTrue(cr.essentials_ok("twitter",
                                         [row("auth_token", host=".x.com")]))

    def test_facebook_needs_both_c_user_and_xs(self):
        self.assertFalse(cr.essentials_ok("facebook", [row("c_user")]))
        self.assertTrue(cr.essentials_ok("facebook",
                                         [row("c_user"), row("xs")]))

    def test_empty_rows_never_pass(self):
        for plat in cr.PLATFORMS:
            self.assertFalse(cr.essentials_ok(plat, []))


class HostMatchTests(TestCase):
    def test_exact_and_subdomain_match(self):
        self.assertTrue(cr.host_matches("instagram.com", ("instagram.com",)))
        self.assertTrue(cr.host_matches("www.instagram.com", ("instagram.com",)))
        self.assertTrue(cr.host_matches(".instagram.com", ("instagram.com",)))

    def test_unrelated_host_does_not_match(self):
        self.assertFalse(cr.host_matches("evilinstagram.com", ("instagram.com",)))
        self.assertFalse(cr.host_matches("instagram.com.evil.test", ("instagram.com",)))


class NetscapeWriterTests(TestCase):
    def test_header_line_present_and_tabs_used(self):
        text = cr.netscape_text([row("sessionid")])
        self.assertTrue(text.startswith("# Netscape HTTP Cookie File\n"))
        fields = text.splitlines()[1].split("\t")
        self.assertEqual(len(fields), 7)
        self.assertEqual(fields[1], "TRUE")      # .instagram.com -> include subdomains
        self.assertEqual(fields[5], "sessionid")

    def test_expired_cookies_are_dropped(self):
        text = cr.netscape_text([row("sessionid", expires=int(time.time()) - 60)])
        self.assertEqual(text, "")

    def test_non_ascii_value_is_refused(self):
        with self.assertRaises(ValueError):
            cr.netscape_text([row("sessionid", value="caf\u00e9")])


class ParseFileTests(TestCase):
    def test_missing_file_is_zero(self):
        with TemporaryDirectory() as d:
            self.assertEqual(cr.parse_file(os.path.join(d, "nope.txt"))[0], 0)

    def test_only_restricts_expiry_to_the_named_cookies(self):
        # `wd` is a real Instagram cookie that expires in days; counting it would
        # make a healthy session look permanently stale.
        with TemporaryDirectory() as d:
            p = os.path.join(d, "instagram.txt")
            with open(p, "w", encoding="ascii", newline="\n") as f:
                f.write(cr.netscape_text([
                    row("wd", expires=int(time.time()) + 86400),
                    row("sessionid", expires=FUTURE),
                ]))
            count, soonest, mtime = cr.parse_file(p, only=("sessionid", "ds_user_id"))
            self.assertEqual(count, 2)
            self.assertAlmostEqual(soonest, FUTURE, delta=2)
            self.assertIsNotNone(mtime)

    def test_httponly_prefix_is_still_counted(self):
        with TemporaryDirectory() as d:
            p = os.path.join(d, "x.txt")
            with open(p, "w", encoding="ascii", newline="\n") as f:
                f.write("#HttpOnly_.x.com\tTRUE\t/\tTRUE\t%d\tauth_token\tv\n" % FUTURE)
            count, soonest, _ = cr.parse_file(p, only=("auth_token",))
            self.assertEqual(count, 1)
            self.assertAlmostEqual(soonest, FUTURE, delta=2)


class StalenessTests(TestCase):
    def _with_dir(self, d):
        return patch.object(cr, "SMDL_COOKIES_DIR", d)

    def test_missing_files_are_stale(self):
        with TemporaryDirectory() as d, self._with_dir(d):
            stale = cr.staleness()
            self.assertEqual(set(stale), set(cr.PLATFORMS))
            self.assertTrue(all(v == "missing" for v in stale.values()))

    def test_fresh_file_is_not_stale(self):
        with TemporaryDirectory() as d, self._with_dir(d):
            with open(os.path.join(d, "instagram.txt"), "w",
                      encoding="ascii", newline="\n") as f:
                f.write(cr.netscape_text([row("sessionid"), row("ds_user_id")]))
            self.assertNotIn("instagram", cr.staleness())

    def test_near_expiry_is_stale(self):
        with TemporaryDirectory() as d, self._with_dir(d):
            soon = int(time.time()) + 86400
            with open(os.path.join(d, "instagram.txt"), "w",
                      encoding="ascii", newline="\n") as f:
                f.write(cr.netscape_text([row("sessionid", expires=soon),
                                          row("ds_user_id", expires=soon)]))
            self.assertIn("instagram", cr.staleness())


class AtomicWriteTests(TestCase):
    def test_writes_file_keeps_one_backup_and_leaves_no_tmp(self):
        with TemporaryDirectory() as d, patch.object(cr, "SMDL_COOKIES_DIR", d):
            dest = os.path.join(d, "instagram.txt")
            self.assertEqual(cr.write_smdl("instagram", [row("sessionid")]), dest)
            first = open(dest, encoding="ascii").read()
            cr.write_smdl("instagram", [row("sessionid", value="second")])
            self.assertEqual(open(dest + ".bak", encoding="ascii").read(), first)
            self.assertIn("second", open(dest, encoding="ascii").read())
            self.assertFalse(os.path.exists(dest + ".tmp"))

    def test_directory_absent_writes_nothing(self):
        # The directory must be patched to a path that does not exist. Without
        # this patch the test writes to the real SMDL_COOKIES_DIR on the box
        # running it (it did, once - the live mirror was restored from its .bak).
        with TemporaryDirectory() as d:
            absent = os.path.join(d, "no-such-dir")
            with patch.object(cr, "SMDL_COOKIES_DIR", absent):
                self.assertIsNone(cr.write_smdl("instagram", [row("sessionid")]))
                self.assertFalse(os.path.exists(absent))


class SessionCookieTests(TestCase):
    def test_shape_and_signature(self):
        cookie = cr._session_cookie("owner-token-for-test")
        self.assertRegex(cookie, r"^\d+\.[A-Za-z0-9_-]{10,}\.[0-9a-f]{64}$")
        body, sig = cookie.rsplit(".", 1)
        want = hmac.new(b"owner-token-for-test", body.encode(),
                        hashlib.sha256).hexdigest()
        self.assertEqual(sig, want)
        self.assertNotIn("owner-token-for-test", cookie)

    def test_two_cookies_differ(self):
        self.assertNotEqual(cr._session_cookie("t"), cr._session_cookie("t"))


class RemoteGapTests(TestCase):
    """Local-fresh + remote-missing must not be called "nothing stale"."""

    def test_absent_platform_is_a_gap(self):
        with TemporaryDirectory() as d, \
                patch.object(cr, "SMDL_COOKIES_DIR", d), \
                patch.object(cr, "api_status", return_value={}):
            with open(os.path.join(d, "instagram.txt"), "w",
                      encoding="ascii", newline="\n") as f:
                f.write(cr.netscape_text([row("sessionid"), row("ds_user_id")]))
            gaps = cr.remote_gaps()
            self.assertTrue(any(g.startswith("instagram") for g in gaps))

    def test_unreachable_remote_reports_no_gaps(self):
        with TemporaryDirectory() as d, patch.object(cr, "SMDL_COOKIES_DIR", d), \
                patch.object(cr, "api_status", return_value=None):
            self.assertEqual(cr.remote_gaps(), [])

    def test_present_and_current_remote_is_not_a_gap(self):
        with TemporaryDirectory() as d, \
                patch.object(cr, "SMDL_COOKIES_DIR", d), \
                patch.object(cr, "api_status",
                             return_value={"instagram": {"present": True,
                                                         "age_days": 0.0}}):
            with open(os.path.join(d, "instagram.txt"), "w",
                      encoding="ascii", newline="\n") as f:
                f.write(cr.netscape_text([row("sessionid"), row("ds_user_id")]))
            self.assertEqual([g for g in cr.remote_gaps()
                              if g.startswith("instagram")], [])


class SecretHygieneTests(TestCase):
    def test_module_source_never_prints_cookie_values(self):
        src = _SCRIPT.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"print\([^)]*\bvalue\b", src))
