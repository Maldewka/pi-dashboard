#!/usr/bin/env python3
"""Tests for the self-updater: versions, preserve list, zip validation,
install/rollback logic, the root helper's unit allow-list, and the HTTP
endpoints. No real network, no real systemd, no sudo."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
import updater  # noqa: E402

helper = SourceFileLoader("pd_helper", str(ROOT / "bin" / "pi-dashboard-update-helper")).load_module()

GOOD_URL = "https://github.com/Maldewka/pi-dashboard/releases/download/v1.4.1/pi-dashboard-1.4.1.zip"


def server_py(version: str) -> str:
    return f'"""Pi Dashboard test server."""\nVERSION = "{version}"\n'


def make_zip(version: str = "1.4.1", prefix: str = "pi-dashboard/", extra: dict | None = None, skip: tuple = ()) -> bytes:
    files = {
        "server.py": server_py(version),
        "static/index.html": "<html>new index</html>",
        "static/settings.html": "<html>new settings</html>",
        "README.md": f"readme {version}",
        "config.example.json": "{}",
        # Files an update must never overwrite even if a zip ships them:
        "config.json": '{"port": 1}',
        "photos/stock.jpg": "STOCK",
        "calendars/sample.ics": "SAMPLE",
    }
    files.update(extra or {})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in files.items():
            if name in skip:
                continue
            zf.writestr(prefix + name, body)
    return buf.getvalue()


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeResp:
    def __init__(self, body: bytes) -> None:
        self._io = io.BytesIO(body)
        self.headers = {"Content-Length": str(len(body))}

    def read(self, n: int = -1) -> bytes:
        return self._io.read(n)

    def __enter__(self) -> "FakeResp":
        return self

    def __exit__(self, *a: object) -> None:
        return None


class VersionTests(unittest.TestCase):
    def test_parse_and_compare(self) -> None:
        self.assertEqual(updater.parse_version("v1.4.0"), (1, 4, 0, None))
        self.assertIsNone(updater.parse_version("1.4"))
        self.assertIsNone(updater.parse_version("latest"))
        self.assertTrue(updater.is_newer("1.4.1", "1.4.0"))
        self.assertTrue(updater.is_newer("v1.10.0", "1.9.9"))  # numeric, not string, compare
        self.assertTrue(updater.is_newer("2.0.0", "1.99.99"))
        self.assertFalse(updater.is_newer("1.4.0", "1.4.0"))
        self.assertFalse(updater.is_newer("1.3.9", "1.4.0"))
        self.assertFalse(updater.is_newer("garbage", "1.4.0"))

    def test_prerelease_sorts_before_release(self) -> None:
        self.assertTrue(updater.is_newer("1.5.0", "1.5.0-rc.1"))
        self.assertFalse(updater.is_newer("1.5.0-rc.1", "1.5.0"))
        self.assertTrue(updater.is_newer("1.5.0-rc.2", "1.5.0-rc.1"))
        self.assertTrue(updater.is_newer("1.5.0-rc.10", "1.5.0-rc.9"))

    def test_server_version_matches_this_release(self) -> None:
        self.assertEqual(server.VERSION, "1.5.1")
        self.assertEqual(updater.read_version(ROOT / "server.py"), server.VERSION)


class PreserveTests(unittest.TestCase):
    def test_defaults_cover_user_data(self) -> None:
        names = updater.preserve_names(Path("/home/u/pi-dashboard"), {})
        for item in ("config.json", "config.json.bak", "cache", "photos", "calendars"):
            self.assertIn(item, names)
        self.assertTrue(updater.is_preserved("photos/a/b.jpg", names))
        self.assertTrue(updater.is_preserved("config.json", names))
        self.assertTrue(updater.is_preserved("cache/google-photos/x.jpg", names))
        self.assertFalse(updater.is_preserved("server.py", names))
        self.assertFalse(updater.is_preserved("photos2/x.jpg", names))  # prefix is not a match

    def test_configured_folders_and_custom_entries(self) -> None:
        app = Path("/home/u/pi-dashboard")
        cfg = {
            "photos": {
                "folder": "my-pics",
                "cache_folder": "/home/u/pi-dashboard/bigcache/google",
                "sources": [{"type": "local", "folder": "family/photos"}, {"type": "google_shared_album", "url": "https://photos.app.goo.gl/x"}],
            },
            "calendars": [{"url": "cal/home.ics"}, {"url": "https://example.com/a.ics"}, {"url": "/mnt/usb/elsewhere.ics"}],
            "update": {"preserve": ["notes.txt", "../evil", "/etc/passwd", "data/mine"]},
        }
        names = updater.preserve_names(app, cfg)
        for item in ("my-pics", "bigcache", "family", "cal", "notes.txt", "data/mine"):
            self.assertIn(item, names)
        self.assertNotIn("../evil", names)
        self.assertNotIn("etc", names)
        self.assertNotIn("mnt", names)
        self.assertNotIn("https:", names)

    def test_repo_setting_is_validated(self) -> None:
        self.assertEqual(updater.update_settings({"update": {"repo": "a/b"}})["repo"], "a/b")
        self.assertEqual(updater.update_settings({"update": {"repo": "not a repo; rm -rf"}})["repo"], updater.DEFAULT_REPO)
        self.assertEqual(updater.update_settings({})["repo"], "Maldewka/pi-dashboard")
        self.assertTrue(updater.update_settings({})["check_daily"])
        self.assertFalse(updater.update_settings({"update": {"check_daily": False}})["check_daily"])


class ZipValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _validate(self, data: bytes, expected: str | None = "1.4.1") -> Path:
        zp = self.dir / "r.zip"
        zp.write_bytes(data)
        return updater.validate_zip(zp, self.dir / "out", expected_version=expected)

    def test_accepts_prefixed_and_flat_and_github_zipball_layouts(self) -> None:
        for prefix in ("pi-dashboard/", "", "Maldewka-pi-dashboard-abc1234/"):
            root = self._validate(make_zip(prefix=prefix))
            self.assertTrue((root / "server.py").is_file(), prefix)
            self.assertEqual(updater.read_version(root / "server.py"), "1.4.1")

    def test_executable_bits_are_kept(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, body in {"server.py": server_py("1.4.1"), "static/index.html": "x", "static/settings.html": "x"}.items():
                zf.writestr(name, body)
            info = zipfile.ZipInfo("install.sh")
            info.external_attr = 0o755 << 16
            zf.writestr(info, "#!/bin/bash\n")
        root = self._validate(buf.getvalue())
        self.assertTrue(os.access(root / "install.sh", os.X_OK))
        self.assertFalse(os.access(root / "server.py", os.X_OK))

    def test_rejects_bad_inputs(self) -> None:
        with self.assertRaisesRegex(updater.UpdateError, "not a valid zip"):
            self._validate(b"this is not a zip")
        with self.assertRaisesRegex(updater.UpdateError, "no server.py"):
            self._validate(make_zip(skip=("server.py",)))
        with self.assertRaisesRegex(updater.UpdateError, "missing static/settings.html"):
            self._validate(make_zip(skip=("static/settings.html",)))
        with self.assertRaisesRegex(updater.UpdateError, "expected 1.4.1"):
            self._validate(make_zip(version="1.4.2"))
        with self.assertRaisesRegex(updater.UpdateError, "does not compile"):
            self._validate(make_zip(extra={"server.py": '"""Pi Dashboard"""\nVERSION = "1.4.1"\ndef broken(:\n'}))
        with self.assertRaisesRegex(updater.UpdateError, "does not look like Pi Dashboard"):
            self._validate(make_zip(extra={"server.py": 'VERSION = "1.4.1"\n'}))
        with self.assertRaisesRegex(updater.UpdateError, "VERSION"):
            self._validate(make_zip(extra={"server.py": '"""Pi Dashboard"""\nprint(1)\n'}))

    def test_rejects_path_traversal_and_symlinks(self) -> None:
        for evil in ("../escape.py", "pi-dashboard/../../escape.py", "/abs/escape.py"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("server.py", server_py("1.4.1"))
                zf.writestr(evil, "x")
            with self.assertRaisesRegex(updater.UpdateError, "unsafe path"):
                self._validate(buf.getvalue())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("server.py", server_py("1.4.1"))
            link = zipfile.ZipInfo("static/link")
            link.external_attr = (0o120777) << 16
            zf.writestr(link, "/etc/passwd")
        with self.assertRaisesRegex(updater.UpdateError, "symbolic links"):
            self._validate(buf.getvalue())
        self.assertFalse((self.dir / "escape.py").exists())

    def test_size_limit(self) -> None:
        old = updater.MAX_UNPACKED_BYTES
        updater.MAX_UNPACKED_BYTES = 10
        try:
            with self.assertRaisesRegex(updater.UpdateError, "safety limit"):
                self._validate(make_zip())
        finally:
            updater.MAX_UNPACKED_BYTES = old


class GitHubTests(unittest.TestCase):
    def release(self, **over) -> dict:
        data = {
            "tag_name": "v1.4.1",
            "name": "Pi Dashboard 1.4.1",
            "body": "Notes here",
            "html_url": "https://github.com/Maldewka/pi-dashboard/releases/tag/v1.4.1",
            "published_at": "2026-12-09T00:00:00Z",
            "zipball_url": "https://api.github.com/repos/Maldewka/pi-dashboard/zipball/v1.4.1",
            "assets": [
                {"name": "notes.txt", "browser_download_url": "https://github.com/x/notes.txt", "size": 1},
                {"name": "pi-dashboard-1.4.1.zip", "browser_download_url": GOOD_URL, "size": 99, "digest": "sha256:ABCDEF"},
            ],
        }
        data.update(over)
        return data

    def opener(self, payload: dict | None = None, error: Exception | None = None):
        seen = []

        def urlopen(req, timeout=None):
            seen.append(req.full_url)
            if error:
                raise error
            return FakeResp(json.dumps(payload).encode())

        urlopen.seen = seen  # type: ignore[attr-defined]
        return urlopen

    def test_prefers_zip_asset_with_digest(self) -> None:
        op = self.opener(self.release())
        rel = updater.fetch_latest_release("Maldewka/pi-dashboard", urlopen=op)
        self.assertEqual(op.seen, ["https://api.github.com/repos/Maldewka/pi-dashboard/releases/latest"])
        self.assertEqual(rel["version"], "1.4.1")
        self.assertEqual(rel["asset"]["kind"], "asset")
        self.assertEqual(rel["asset"]["url"], GOOD_URL)
        self.assertEqual(rel["asset"]["sha256"], "abcdef")
        self.assertEqual(rel["notes"], "Notes here")

    def test_falls_back_to_zipball(self) -> None:
        rel = updater.fetch_latest_release("a/b", urlopen=self.opener(self.release(assets=[])))
        self.assertEqual(rel["asset"]["kind"], "zipball")
        self.assertIn("/zipball/", rel["asset"]["url"])

    def test_errors_are_plain(self) -> None:
        e404 = urllib.error.HTTPError("u", 404, "nf", {}, None)  # type: ignore[arg-type]
        with self.assertRaisesRegex(updater.UpdateError, "no releases found"):
            updater.fetch_latest_release("a/b", urlopen=self.opener(error=e404))
        e403 = urllib.error.HTTPError("u", 403, "rl", {}, None)  # type: ignore[arg-type]
        with self.assertRaisesRegex(updater.UpdateError, "rate limit"):
            updater.fetch_latest_release("a/b", urlopen=self.opener(error=e403))
        with self.assertRaisesRegex(updater.UpdateError, "could not reach GitHub"):
            updater.fetch_latest_release("a/b", urlopen=self.opener(error=urllib.error.URLError("offline")))
        with self.assertRaisesRegex(updater.UpdateError, "not a version"):
            updater.fetch_latest_release("a/b", urlopen=self.opener(self.release(tag_name="nightly")))
        with self.assertRaisesRegex(updater.UpdateError, "invalid update repo"):
            updater.fetch_latest_release("../../etc", urlopen=self.opener(self.release()))

    def test_only_github_https_hosts_are_allowed(self) -> None:
        updater.check_download_url(GOOD_URL)
        updater.check_download_url("https://objects.githubusercontent.com/x")
        updater.check_download_url("https://api.github.com/repos/a/b/zipball/v1")
        for bad in ("http://github.com/x.zip", "https://evil.com/x.zip", "https://github.com.evil.com/x", "https://notgithub.com/x", "file:///etc/passwd"):
            with self.assertRaises(updater.UpdateError, msg=bad):
                updater.check_download_url(bad)

    def test_check_for_update_flags_newer_only(self) -> None:
        op = self.opener(self.release())
        self.assertTrue(updater.check_for_update("a/b", "1.4.0", urlopen=op)["update_available"])
        self.assertFalse(updater.check_for_update("a/b", "1.4.1", urlopen=op)["update_available"])
        self.assertFalse(updater.check_for_update("a/b", "2.0.0", urlopen=op)["update_available"])


class DownloadTests(unittest.TestCase):
    def test_download_accepts_anything_so_zipball_urls_work(self) -> None:
        seen = {}

        def urlopen(req, timeout=None):
            seen["accept"] = req.get_header("Accept")
            seen["url"] = req.full_url
            return FakeResp(b"zipdata")

        with tempfile.TemporaryDirectory() as raw:
            dest = Path(raw) / "z.zip"
            digest = updater.download_file("https://api.github.com/repos/a/b/zipball/v1.4.1", dest, urlopen=urlopen)
            self.assertEqual(dest.read_bytes(), b"zipdata")
        self.assertEqual(seen["accept"], "*/*")  # GitHub returns 415 for application/octet-stream here
        import hashlib
        self.assertEqual(digest, hashlib.sha256(b"zipdata").hexdigest())

    def test_size_limit_and_empty_download(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            dest = Path(raw) / "z.zip"
            with self.assertRaisesRegex(updater.UpdateError, "safety limit"):
                updater.download_file(GOOD_URL, dest, urlopen=lambda r, timeout=None: FakeResp(b"x" * 50), max_bytes=10)
            with self.assertRaisesRegex(updater.UpdateError, "empty"):
                updater.download_file(GOOD_URL, dest, urlopen=lambda r, timeout=None: FakeResp(b""))


class SameOriginTests(unittest.TestCase):
    base = {"Host": "pi.local:8080", "X-Requested-With": "PiDashboard"}

    def test_cases(self) -> None:
        ok = updater.request_is_same_origin
        self.assertTrue(ok(self.base))
        self.assertTrue(ok({**self.base, "Origin": "http://pi.local:8080"}))
        self.assertTrue(ok({**self.base, "Referer": "http://pi.local:8080/settings"}))
        self.assertFalse(ok({**self.base, "Origin": "http://evil.example"}))
        self.assertFalse(ok({**self.base, "Origin": "null"}))
        self.assertFalse(ok({**self.base, "Referer": "http://evil.example/page"}))
        self.assertFalse(ok({**self.base, "Sec-Fetch-Site": "cross-site"}))
        self.assertFalse(ok({"Host": "pi.local:8080"}))  # missing custom header
        self.assertFalse(ok({"Host": "pi.local:8080", "X-Requested-With": "XMLHttpRequest"}))
        self.assertFalse(ok({"X-Requested-With": "PiDashboard"}))  # no Host


class InstallFixture(unittest.TestCase):
    """A fake install on disk plus fakes for download, helper and health."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.app = self.home / "pi-dashboard"
        (self.app / "static").mkdir(parents=True)
        (self.app / "photos").mkdir()
        (self.app / "calendars").mkdir()
        (self.app / "cache" / "google-photos").mkdir(parents=True)
        (self.app / "server.py").write_text(server_py("1.4.0"))
        (self.app / "old_module.py").write_text("old")
        (self.app / "static" / "index.html").write_text("OLD INDEX")
        (self.app / "static" / "settings.html").write_text("OLD SETTINGS")
        (self.app / "config.json").write_text(json.dumps({"port": 18080, "calendars": [{"url": "calendars/mine.ics"}]}))
        (self.app / "config.json.bak").write_text("BAK")
        (self.app / "photos" / "mine.jpg").write_text("MY PHOTO")
        (self.app / "calendars" / "mine.ics").write_text("MY CAL")
        (self.app / "cache" / "google-photos" / "c.jpg").write_text("CACHED")
        self.clock = FakeClock()
        self.calls: list[str] = []
        self.serving: dict = {"version": "1.4.0"}  # what /api/health answers
        self.zip_bytes = make_zip("1.4.1")
        self.new_server_works = True
        self.logs: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def fake_helper(self, verb: str) -> None:
        self.calls.append(verb)
        if verb == "restart":
            installed = updater.read_version(self.app / "server.py")
            broken = installed == "1.4.1" and not self.new_server_works
            self.serving["version"] = None if broken else installed

    def health_urlopen(self, req, timeout=None):
        v = self.serving["version"]
        if v is None:
            raise urllib.error.URLError("connection refused")
        return FakeResp(json.dumps({"ok": True, "version": v}).encode())

    def download_urlopen(self, req, timeout=None):
        return FakeResp(self.zip_bytes)

    def ctx(self, **over) -> updater.Context:
        kw = dict(
            urlopen=self.download_urlopen,
            helper=self.fake_helper,
            health_urlopen=self.health_urlopen,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
            log=self.logs.append,
            installed_helper=None,
        )
        kw.update(over)
        return updater.Context(self.app, **kw)

    def job(self, **over) -> dict:
        job = {"action": "install", "tag": "v1.4.1", "version": "1.4.1", "asset": {"kind": "asset", "url": GOOD_URL, "sha256": None}}
        job.update(over)
        return job

    def user_data_snapshot(self) -> dict:
        return {
            "config.json": (self.app / "config.json").read_text(),
            "config.json.bak": (self.app / "config.json.bak").read_text(),
            "photos/mine.jpg": (self.app / "photos" / "mine.jpg").read_text(),
            "calendars/mine.ics": (self.app / "calendars" / "mine.ics").read_text(),
            "cache/google-photos/c.jpg": (self.app / "cache" / "google-photos" / "c.jpg").read_text(),
        }

    def status(self, ctx: updater.Context) -> dict:
        return ctx.status.read()


class InstallFlowTests(InstallFixture):
    def test_successful_update_keeps_user_data_and_keeps_backup(self) -> None:
        before = self.user_data_snapshot()
        ctx = self.ctx()
        self.assertTrue(updater.run_install(ctx, self.job()))
        st = self.status(ctx)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["to_version"], "1.4.1")
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.1")
        self.assertEqual((self.app / "static" / "index.html").read_text(), "<html>new index</html>")
        self.assertEqual(self.user_data_snapshot(), before)  # even though the zip shipped config.json/photos/calendars
        self.assertFalse((self.app / "photos" / "stock.jpg").exists())
        self.assertFalse((self.app / "calendars" / "sample.ics").exists())
        self.assertEqual(self.calls, ["refresh-units", "restart"])
        # Backup of the old code exists and is the old version
        prev = self.home / "pi-dashboard.prev"
        self.assertEqual(updater.read_version(prev / "server.py"), "1.4.0")
        self.assertEqual((prev / "static" / "index.html").read_text(), "OLD INDEX")
        self.assertFalse((prev / "photos").exists())  # big user data is not copied into the backup
        info = updater.prev_info(self.app, "1.4.1")
        self.assertTrue(info["available"])
        self.assertEqual(info["version"], "1.4.0")
        # temp work dir cleaned up
        self.assertEqual([p.name for p in (self.home / ".pi-dashboard-update").glob("work-*")], [])

    def test_failed_health_check_rolls_back_automatically(self) -> None:
        self.new_server_works = False
        before = self.user_data_snapshot()
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job()))
        st = self.status(ctx)
        self.assertEqual(st["state"], "rolled_back")
        self.assertIn("health check", st["error"])
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.0")
        self.assertEqual((self.app / "static" / "index.html").read_text(), "OLD INDEX")
        self.assertEqual((self.app / "old_module.py").read_text(), "old")
        self.assertEqual(self.user_data_snapshot(), before)
        # restarted again on the old files and it answers with the old version
        self.assertEqual(self.calls, ["refresh-units", "restart", "refresh-units", "restart"])
        self.assertEqual(self.serving["version"], "1.4.0")
        self.assertGreaterEqual(self.clock.t, 30)  # waited the full 30s before giving up

    def test_files_added_by_the_new_version_are_removed_on_rollback(self) -> None:
        self.new_server_works = False
        self.zip_bytes = make_zip("1.4.1", extra={"new_module.py": "new", "static/new.js": "js"})
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job()))
        self.assertFalse((self.app / "new_module.py").exists())
        self.assertFalse((self.app / "static" / "new.js").exists())
        self.assertEqual(self.status(ctx)["state"], "rolled_back")

    def test_helper_failure_rolls_back_too(self) -> None:
        def bad_helper(verb: str) -> None:
            self.calls.append(verb)
            if verb == "restart" and updater.read_version(self.app / "server.py") == "1.4.1":
                raise updater.UpdateError("helper restart failed: sudo: a password is required")
            if verb == "restart":
                self.serving["version"] = updater.read_version(self.app / "server.py")

        ctx = self.ctx(helper=bad_helper)
        self.assertFalse(updater.run_install(ctx, self.job()))
        self.assertEqual(self.status(ctx)["state"], "rolled_back")
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.0")

    def test_bad_zip_changes_nothing_and_never_restarts(self) -> None:
        self.zip_bytes = b"<html>404 not found</html>"
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job()))
        self.assertEqual(self.status(ctx)["state"], "failed")
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.0")
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / "pi-dashboard.prev").exists())

    def test_version_mismatch_inside_zip_is_refused(self) -> None:
        self.zip_bytes = make_zip("1.4.9")  # job says 1.4.1
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job()))
        self.assertEqual(self.status(ctx)["state"], "failed")
        self.assertEqual(self.calls, [])
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.0")

    def test_checksum_mismatch_is_refused(self) -> None:
        job = self.job(asset={"kind": "asset", "url": GOOD_URL, "sha256": "0" * 64})
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, job))
        self.assertIn("checksum", self.status(ctx)["error"])
        self.assertEqual(self.calls, [])

    def test_matching_checksum_is_accepted(self) -> None:
        import hashlib
        digest = hashlib.sha256(self.zip_bytes).hexdigest()
        ctx = self.ctx()
        self.assertTrue(updater.run_install(ctx, self.job(asset={"kind": "asset", "url": GOOD_URL, "sha256": digest})))

    def test_refuses_non_newer_and_non_github_urls(self) -> None:
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job(version="1.4.0", tag="v1.4.0")))
        self.assertEqual(self.calls, [])
        ctx = self.ctx()
        self.assertFalse(updater.run_install(ctx, self.job(asset={"kind": "asset", "url": "https://evil.example/x.zip"})))
        self.assertIn("non-GitHub", self.status(ctx)["error"])

    def test_custom_preserve_entries_survive(self) -> None:
        (self.app / "notes.txt").write_text("MINE")
        cfg = json.loads((self.app / "config.json").read_text())
        cfg["update"] = {"preserve": ["notes.txt", "README.md"]}
        (self.app / "config.json").write_text(json.dumps(cfg))
        (self.app / "README.md").write_text("MY README")
        self.zip_bytes = make_zip("1.4.1", extra={"notes.txt": "FROM RELEASE"})
        ctx = self.ctx()
        self.assertTrue(updater.run_install(ctx, self.job()))
        self.assertEqual((self.app / "notes.txt").read_text(), "MINE")
        self.assertEqual((self.app / "README.md").read_text(), "MY README")

    def test_new_helper_notice(self) -> None:
        (self.home / "installed-helper").write_text("old helper")
        self.zip_bytes = make_zip("1.4.1", extra={"bin/pi-dashboard-update-helper": "new helper"})
        ctx = self.ctx(installed_helper=self.home / "installed-helper")
        self.assertTrue(updater.run_install(ctx, self.job()))
        self.assertTrue(any("install.sh" in n for n in self.status(ctx)["notices"]))

    def test_progress_is_recorded(self) -> None:
        ctx = self.ctx()
        updater.run_install(ctx, self.job())
        log = "\n".join(self.status(ctx)["log"])
        for phrase in ("Downloading", "Verifying", "Backing up", "Installing", "Restarting", "Waiting", "Updated from 1.4.0 to 1.4.1"):
            self.assertIn(phrase, log)


class RollbackJobTests(InstallFixture):
    def test_manual_rollback_restores_previous_version(self) -> None:
        ctx = self.ctx()
        self.assertTrue(updater.run_install(ctx, self.job()))
        self.calls.clear()
        before = self.user_data_snapshot()
        self.zip_bytes = b""
        ctx2 = self.ctx()
        self.assertTrue(updater.run_rollback(ctx2))
        self.assertEqual(updater.read_version(self.app / "server.py"), "1.4.0")
        self.assertEqual(self.serving["version"], "1.4.0")
        self.assertEqual(self.user_data_snapshot(), before)
        self.assertEqual(self.calls, ["refresh-units", "restart"])
        self.assertEqual(self.status(ctx2)["state"], "done")
        # nothing further to roll back to now
        self.assertFalse(updater.prev_info(self.app, "1.4.0")["available"])
        self.assertFalse(updater.run_rollback(self.ctx()))

    def test_rollback_without_backup_fails_cleanly(self) -> None:
        ctx = self.ctx()
        self.assertFalse(updater.run_rollback(ctx))
        self.assertEqual(self.status(ctx)["state"], "failed")
        self.assertEqual(self.calls, [])


class RunJobTests(InstallFixture):
    def test_run_job_consumes_job_file_and_serialises_runs(self) -> None:
        ctx = self.ctx()
        ctx.state_dir.mkdir(parents=True)
        (ctx.state_dir / "job.json").write_text(json.dumps(self.job()))
        self.assertEqual(updater.run_job(ctx), 0)
        self.assertFalse((ctx.state_dir / "job.json").exists())
        self.assertEqual(self.status(ctx)["state"], "done")

    def test_no_job_is_a_noop(self) -> None:
        ctx = self.ctx()
        self.assertEqual(updater.run_job(ctx), 0)
        self.assertEqual(self.calls, [])

    def test_second_runner_backs_off_while_locked(self) -> None:
        import fcntl
        ctx = self.ctx()
        ctx.state_dir.mkdir(parents=True)
        (ctx.state_dir / "job.json").write_text(json.dumps(self.job()))
        with (ctx.state_dir / "update.lock").open("a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(updater.run_job(ctx), 0)
        self.assertEqual(self.calls, [])
        self.assertTrue((ctx.state_dir / "job.json").exists())


class HealthCheckTests(unittest.TestCase):
    def test_passes_when_version_matches_and_waits_for_restart(self) -> None:
        clock = FakeClock()
        answers = iter([urllib.error.URLError("down"), {"ok": True, "version": "1.4.0"}, {"ok": True, "version": "1.4.1"}])

        def urlopen(req, timeout=None):
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return FakeResp(json.dumps(a).encode())

        self.assertTrue(updater.wait_for_health(8080, "1.4.1", urlopen=urlopen, sleep=clock.sleep, monotonic=clock.monotonic))
        self.assertEqual(clock.t, 2.0)

    def test_times_out_after_30_seconds(self) -> None:
        clock = FakeClock()

        def urlopen(req, timeout=None):
            raise urllib.error.URLError("down")

        self.assertFalse(updater.wait_for_health(8080, "1.4.1", urlopen=urlopen, sleep=clock.sleep, monotonic=clock.monotonic))
        self.assertEqual(clock.t, 30.0)


class StatusFileTests(unittest.TestCase):
    def test_active_detection_ignores_stale_state(self) -> None:
        now = time.time()
        self.assertTrue(updater.is_active({"state": "installing", "updated_at": now - 5}, now))
        self.assertFalse(updater.is_active({"state": "installing", "updated_at": now - 5000}, now))
        self.assertFalse(updater.is_active({"state": "done", "updated_at": now}, now))
        self.assertFalse(updater.is_active({}, now))


class HelperTests(unittest.TestCase):
    def test_shipped_unit_templates_pass_the_allow_list(self) -> None:
        for name in helper.UNITS:
            helper.validate_unit((ROOT / "systemd" / name).read_text(), name)

    def test_rendering_uses_root_owned_conf_values(self) -> None:
        conf = {"USER": "pi", "GROUP": "pi", "APPDIR": "/home/pi/pi-dashboard", "PYTHON": "/usr/bin/python3"}
        text = helper.render_unit((ROOT / "systemd" / "pi-dashboard.service").read_text(), conf)
        self.assertIn("User=pi", text)
        self.assertIn("ExecStart=/usr/bin/python3 /home/pi/pi-dashboard/server.py --config /home/pi/pi-dashboard/config.json", text)
        self.assertNotIn("__", text)

    def test_hostile_templates_are_rejected(self) -> None:
        good = (ROOT / "systemd" / "pi-dashboard.service").read_text()
        bad_variants = {
            "root user": good.replace("User=__USER__", "User=root"),
            "other exec": good.replace("ExecStart=__PYTHON__ __APPDIR__/server.py", "ExecStart=/bin/sh -c 'id'"),
            "exec elsewhere": good.replace("__APPDIR__/server.py", "/tmp/evil.py"),
            "exec pre": good.replace("[Service]\n", "[Service]\nExecStartPre=/bin/sh -c id\n"),
            "exec post plus": good.replace("[Service]\n", "[Service]\nExecStartPost=+/bin/sh\n"),
            "capabilities": good.replace("[Service]\n", "[Service]\nAmbientCapabilities=CAP_SYS_ADMIN\n"),
            "extra section": good + "\n[Socket]\nListenStream=1\n",
            "continuation": good.replace("Restart=always", "Restart=always \\"),
            "no user": good.replace("User=__USER__\n", ""),
            "chained args": good.replace("--config __APPDIR__/config.json", "--config __APPDIR__/config.json; rm -rf /"),
            "bad env": good.replace("Environment=PYTHONUNBUFFERED=1", "Environment=LD_PRELOAD=/tmp/x.so evil"),
        }
        for label, text in bad_variants.items():
            with self.assertRaises(helper.HelperError, msg=label):
                helper.validate_unit(text, "pi-dashboard.service")

    def test_refresh_units_writes_only_the_two_fixed_units(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            raw_p = Path(raw)
            app = raw_p / "app"
            (app / "systemd").mkdir(parents=True)
            for name in helper.UNITS:
                (app / "systemd" / name).write_text((ROOT / "systemd" / name).read_text())
            (app / "systemd" / "greenline-trigger.service").write_text("[Service]\nExecStart=/bin/evil\n")
            units = raw_p / "units"
            units.mkdir()
            conf = {"USER": "pi", "GROUP": "pi", "APPDIR": str(app), "PYTHON": "/usr/bin/python3"}
            helper.refresh_units(conf, unit_dir=str(units), reload=False)
            self.assertEqual(sorted(p.name for p in units.iterdir()), sorted(helper.UNITS))
            # an invalid template stops everything before anything is written
            (app / "systemd" / "pi-dashboard-update.service").write_text("[Service]\nUser=root\nGroup=root\nExecStart=/bin/sh\n")
            for p in units.iterdir():
                p.unlink()
            with self.assertRaises(helper.HelperError):
                helper.refresh_units(conf, unit_dir=str(units), reload=False)
            self.assertEqual(list(units.iterdir()), [])

    def test_cli_accepts_only_fixed_verbs(self) -> None:
        exe = str(ROOT / "bin" / "pi-dashboard-update-helper")
        for args in ([], ["bogus"], ["restart", "extra"], ["start-update; id"], ["../../bin/sh"]):
            proc = subprocess.run([sys.executable, exe, *args], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 64, args)
        proc = subprocess.run([sys.executable, exe, "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), helper.HELPER_VERSION)
        if os.geteuid() != 0:
            proc = subprocess.run([sys.executable, exe, "restart"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 77)  # refuses to run unprivileged

    def test_installer_sudoers_rule_is_narrow(self) -> None:
        text = (ROOT / "install.sh").read_text()
        m = re.search(r'echo "\$USER_NAME ALL=\(root\) NOPASSWD: (.+)"', text)
        self.assertIsNotNone(m)
        rule = m.group(1)  # type: ignore[union-attr]
        cmds = [c.strip() for c in rule.split(",")]
        self.assertEqual(
            cmds,
            ["$HELPER_DST start-update", "$HELPER_DST restart", "$HELPER_DST refresh-units"],
        )
        self.assertNotIn("*", rule)
        self.assertNotIn("ALL=(ALL", text)
        self.assertIn('HELPER_DST="/usr/local/sbin/pi-dashboard-update-helper"', text)
        self.assertIn("visudo -cf", text)  # validated before it is installed
        self.assertIn("install -m 755 -o root -g root", text)  # root-owned copy, not a symlink
        self.assertNotRegex(text, r"ln -s\S* .*pi-dashboard-update-helper")

    def test_main_service_no_longer_sets_nonewprivileges(self) -> None:
        # sudo cannot work under NoNewPrivileges; the update unit explains why.
        main_unit = (ROOT / "systemd" / "pi-dashboard.service").read_text()
        self.assertNotRegex(main_unit, r"(?m)^NoNewPrivileges=true")
        self.assertNotRegex((ROOT / "systemd" / "pi-dashboard-update.service").read_text(), r"(?m)^NoNewPrivileges=true")


class EndpointTests(unittest.TestCase):
    HDR = {"X-Requested-With": "PiDashboard", "Content-Type": "application/json"}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg_path = self.dir / "config.json"
        self.start({"update": {"state_dir": str(self.dir / "state")}})
        self.queued: list = []
        self.checks = 0
        self.release = {
            "tag": "v1.5.2", "version": "1.5.2", "name": "x", "notes": "Fixes", "html_url": "u", "published_at": "",
            "asset": {"kind": "asset", "name": "a.zip", "url": GOOD_URL, "size": 1, "sha256": None},
        }
        self._orig_warm = server.warm_caches
        server.warm_caches = lambda dash: None  # saving settings must not hit the network in tests
        self._orig = (server.updater.check_for_update, server.updater.queue_job, server.updater.HELPER_PATH)
        server.updater.check_for_update = self.fake_check
        server.updater.queue_job = lambda app, cfg, job, run=None: self.queued.append(job)
        server.updater.run_check.__globals__["check_for_update"] = self.fake_check

    def fake_check(self, repo, current, urlopen=None):
        self.checks += 1
        return {
            "checked_at": time.time(), "repo": repo, "current_version": current, "latest": self.release,
            "update_available": updater.is_newer(self.release["version"], current),
        }

    def start(self, cfg: dict) -> None:
        if hasattr(self, "httpd"):
            self.stop()
        cfg = dict(cfg)
        cfg.setdefault("update", {"state_dir": str(self.dir / "state")})
        self.cfg_path.write_text(json.dumps(cfg))
        dash = server.Dashboard(server.load_config(self.cfg_path), self.cfg_path)
        server.Handler.dashboard = dash
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def tearDown(self) -> None:
        self.stop()
        server.warm_caches = self._orig_warm
        server.updater.check_for_update, server.updater.queue_job, _ = self._orig
        server.updater.run_check.__globals__["check_for_update"] = self._orig[0]
        self.tmp.cleanup()

    def call(self, method: str, path: str, headers: dict | None = None, body: bytes = b"{}"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body if method == "POST" else None, method=method)
        for k, v in (headers if headers is not None else self.HDR).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"{}"), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), exc.headers

    def test_health_reports_new_version(self) -> None:
        status, data, _ = self.call("GET", "/api/health", {})
        self.assertEqual((status, data["version"]), (200, "1.5.1"))

    def test_status_endpoint(self) -> None:
        status, data, _ = self.call("GET", "/api/update/status", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["version"], "1.5.1")
        self.assertEqual(data["repo"], "Maldewka/pi-dashboard")
        self.assertFalse(data["update_available"])
        self.assertFalse(data["running"])

    def test_update_actions_are_post_only(self) -> None:
        for path in ("/api/update/check", "/api/update/install", "/api/update/rollback"):
            status, data, headers = self.call("GET", path, {})
            self.assertEqual(status, 405, path)
            self.assertEqual(headers.get("Allow"), "POST")
            status, _, _ = self.call("DELETE", path, {})
            self.assertEqual(status, 404, path)
        self.assertEqual(self.queued, [])
        self.assertEqual(self.checks, 0)

    def test_cross_origin_and_missing_header_are_blocked(self) -> None:
        cases = [
            {"Content-Type": "application/json"},
            {**self.HDR, "Origin": "http://evil.example"},
            {**self.HDR, "Origin": "null"},
            {**self.HDR, "Referer": "http://evil.example/x"},
            {**self.HDR, "Sec-Fetch-Site": "cross-site"},
        ]
        for headers in cases:
            for path in ("/api/update/check", "/api/update/install", "/api/update/rollback"):
                status, data, _ = self.call("POST", path, headers)
                self.assertEqual(status, 403, (path, headers))
        self.assertEqual(self.queued, [])
        self.assertEqual(self.checks, 0)

    def test_same_origin_check_and_install_queue(self) -> None:
        status, data, _ = self.call("POST", "/api/update/check", {**self.HDR, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["update_available"])
        self.assertEqual(data["latest_version"], "1.5.2")
        self.assertEqual(data["checked"]["latest"]["notes"], "Fixes")
        status, data, _ = self.call("POST", "/api/update/install")
        self.assertEqual(status, 202, data)
        self.assertEqual(len(self.queued), 1)
        job = self.queued[0]
        self.assertEqual((job["action"], job["version"], job["tag"]), ("install", "1.5.2", "v1.5.2"))
        self.assertEqual(job["asset"]["url"], GOOD_URL)

    def test_install_ignores_client_supplied_urls(self) -> None:
        body = json.dumps({"asset": {"url": "https://evil.example/x.zip"}, "version": "9.9.9"}).encode()
        status, _, _ = self.call("POST", "/api/update/install", body=body)
        self.assertEqual(status, 202)
        self.assertEqual(self.queued[0]["asset"]["url"], GOOD_URL)
        self.assertEqual(self.queued[0]["version"], "1.5.2")

    def test_install_when_up_to_date_is_refused(self) -> None:
        self.release["version"] = "1.4.0"
        self.release["tag"] = "v1.4.0"
        status, data, _ = self.call("POST", "/api/update/install")
        self.assertEqual(status, 409)
        self.assertEqual(self.queued, [])

    def test_rollback_requires_a_previous_version(self) -> None:
        orig = server.updater.prev_info
        try:
            server.updater.prev_info = lambda app, cur: {"version": None, "available": False}
            status, _, _ = self.call("POST", "/api/update/rollback")
            self.assertEqual(status, 409)
            self.assertEqual(self.queued, [])
            server.updater.prev_info = lambda app, cur: {"version": "1.3.0", "available": True}
            status, _, _ = self.call("POST", "/api/update/rollback")
            self.assertEqual(status, 202)
            self.assertEqual(self.queued, [{"action": "rollback"}])
        finally:
            server.updater.prev_info = orig

    def test_errors_from_the_updater_are_reported(self) -> None:
        def boom(app, cfg, job, run=None):
            raise updater.UpdateError("the update helper is not installed; run ./install.sh once on the Pi")

        server.updater.queue_job = boom
        status, data, _ = self.call("POST", "/api/update/install")
        self.assertEqual(status, 500)
        self.assertIn("install.sh", data["error"])

        def busy(app, cfg, job, run=None):
            raise updater.UpdateError("an update is already running")

        server.updater.queue_job = busy
        status, data, _ = self.call("POST", "/api/update/install")
        self.assertEqual(status, 409)

    def test_password_protection_matches_settings_saving(self) -> None:
        self.start({"settings_password": "hunter2", "update": {"state_dir": str(self.dir / "state")}})
        for method, path in (("GET", "/api/update/status"), ("POST", "/api/update/check"), ("POST", "/api/update/install"), ("POST", "/api/update/rollback")):
            status, _, _ = self.call(method, path)
            self.assertEqual(status, 401, path)
        status, _, _ = self.call("POST", "/api/config", {**self.HDR})
        self.assertEqual(status, 401)  # same gate as saving settings
        self.assertEqual(self.queued, [])
        status, data, _ = self.call("POST", "/api/update/check", {**self.HDR, "X-Settings-Password": "hunter2"})
        self.assertEqual(status, 200, data)
        status, _, _ = self.call("POST", "/api/update/check", {**self.HDR, "X-Settings-Password": "wrong"})
        self.assertEqual(status, 401)

    def test_update_block_survives_saving_settings(self) -> None:
        cfg = json.loads(self.cfg_path.read_text())
        cfg["update"] = {"repo": "someone/else", "check_daily": False, "preserve": ["mine"], "state_dir": str(self.dir / "state")}
        status, data, _ = self.call("POST", "/api/config", body=json.dumps({"config": cfg}).encode())
        self.assertEqual(status, 200, data)
        saved = json.loads(self.cfg_path.read_text())
        self.assertEqual(saved["update"]["repo"], "someone/else")
        self.assertFalse(saved["update"]["check_daily"])
        self.assertEqual(saved["update"]["preserve"], ["mine"])


class DailyCheckTests(unittest.TestCase):
    def test_quiet_daily_check_only_records_and_respects_flag(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            app = Path(raw) / "pi-dashboard"
            app.mkdir()
            calls: list = []
            stop = threading.Event()

            def check(app_dir, config, version):
                calls.append(version)
                stop.set()

            cfg = {"update": {"state_dir": str(Path(raw) / "s")}}
            updater.daily_check_loop(lambda: cfg, app, "1.4.0", first_delay=0, poll=0.01, stop=stop, check=check)
            self.assertEqual(calls, ["1.4.0"])
            # disabled -> never checks
            stop2 = threading.Event()
            calls.clear()
            cfg2 = {"update": {"check_daily": False, "state_dir": str(Path(raw) / "s")}}
            threading.Timer(0.1, stop2.set).start()
            updater.daily_check_loop(lambda: cfg2, app, "1.4.0", first_delay=0, poll=0.01, stop=stop2, check=check)
            self.assertEqual(calls, [])
            # fresh last-check -> skip
            updater.write_json_atomic(updater.last_check_path(Path(raw) / "s"), {"checked_at": time.time()})
            stop3 = threading.Event()
            cfg3 = {"update": {"state_dir": str(Path(raw) / "s")}}
            threading.Timer(0.1, stop3.set).start()
            updater.daily_check_loop(lambda: cfg3, app, "1.4.0", first_delay=0, poll=0.01, stop=stop3, check=check)
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
