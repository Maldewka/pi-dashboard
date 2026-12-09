#!/usr/bin/env python3
"""Tests for settings backup/restore, snapshots, kiosk single-instance lock and
Chromium install. No network."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backup  # noqa: E402
import server  # noqa: E402
import updater  # noqa: E402

ICS_A = "BEGIN:VCALENDAR\nVERSION:2.0\nX-WR-CALNAME:A\nEND:VCALENDAR\n"
ICS_B = "BEGIN:VCALENDAR\nVERSION:2.0\nX-WR-CALNAME:B\nEND:VCALENDAR\n"


def make_install(base: Path, config: dict | None = None) -> Path:
    app = base / "pi-dashboard"
    (app / "calendars").mkdir(parents=True)
    (app / "photos").mkdir()
    cfg = config if config is not None else {
        "port": 18080,
        "timezone": "America/Chicago",
        "settings_password": "",
        "calendars": [
            {"name": "Local", "url": "calendars/family.ics", "color": "#fff"},
            {"name": "Holidays", "url": "https://example.com/h.ics", "color": "#fff"},
        ],
        "photos": {"folder": "photos", "sources": [{"type": "local", "name": "Local", "folder": "photos"}]},
    }
    (app / "config.json").write_text(json.dumps(cfg, indent=2))
    (app / "calendars" / "family.ics").write_text(ICS_A)
    (app / "photos" / "one.jpg").write_bytes(b"\xff\xd8PHOTO-ONE")
    (app / "photos" / "two.png").write_bytes(b"\x89PNGPHOTO-TWO")
    (app / "photos" / "notes.txt").write_text("not a photo")
    return app


def zip_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return sorted(zf.namelist())


class BuildBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_install(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_backup_has_config_and_local_calendars_but_not_photos(self) -> None:
        data, manifest = backup.build_backup(self.app / "config.json", "1.4.1")
        names = zip_names(data)
        self.assertIn("config.json", names)
        self.assertIn("manifest.json", names)
        self.assertTrue(any(n.startswith("calendars/") and n.endswith("family.ics") for n in names), names)
        self.assertFalse(any(n.startswith("photos/") for n in names))
        self.assertFalse(manifest["includes_photos"])
        parsed = backup.parse_backup(data)
        self.assertEqual(parsed["config"]["timezone"], "America/Chicago")
        self.assertEqual(len(parsed["files"]), 1)
        self.assertEqual(next(iter(parsed["files"].values())).decode(), ICS_A)

    def test_include_photos_option_adds_only_image_files(self) -> None:
        data, manifest = backup.build_backup(self.app / "config.json", "1.4.1", include_photos=True)
        names = zip_names(data)
        photos = [n for n in names if n.startswith("photos/")]
        self.assertEqual(len(photos), 2)
        self.assertTrue(manifest["includes_photos"])
        self.assertFalse(any(n.endswith("notes.txt") for n in names))

    def test_filename_and_missing_calendar(self) -> None:
        self.assertRegex(backup.backup_filename(), r"^pi-dashboard-backup-\d{8}\.zip$")
        self.assertRegex(backup.backup_filename(True), r"-with-photos\.zip$")
        (self.app / "calendars" / "family.ics").unlink()
        _, manifest = backup.build_backup(self.app / "config.json", "1.4.1")
        self.assertTrue(any("not found" in n for n in manifest["notes"]))

    def test_remote_calendars_are_not_treated_as_files(self) -> None:
        cals, photos = backup.local_references(json.loads((self.app / "config.json").read_text()), self.app)
        self.assertEqual([c["value"] for c in cals], ["calendars/family.ics"])
        self.assertEqual([p["value"] for p in photos], ["photos"])


class ParseBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_install(Path(self.tmp.name))
        self.data, _ = backup.build_backup(self.app / "config.json", "1.4.1", include_photos=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _rezip(self, mutate) -> bytes:
        src = zipfile.ZipFile(io.BytesIO(self.data))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as zf:
            for info in src.infolist():
                body = src.read(info)
                res = mutate(info.filename, body)
                if res is None:
                    continue
                name, body = res
                zf.writestr(name, body)
        return out.getvalue()

    def test_roundtrip(self) -> None:
        parsed = backup.parse_backup(self.data)
        self.assertEqual(parsed["source"], "zip")
        self.assertEqual(parsed["manifest"]["app_version"], "1.4.1")

    def test_plain_config_json_is_accepted(self) -> None:
        parsed = backup.parse_backup(json.dumps({"timezone": "UTC", "port": 1}).encode())
        self.assertEqual(parsed["source"], "json")
        self.assertEqual(parsed["config"]["timezone"], "UTC")

    def test_rejects_garbage_and_unrelated_json(self) -> None:
        for bad in (b"", b"hello world", b"[1,2]", b'{"foo": 1}', b'{"calendars": "nope"}'):
            with self.assertRaises(backup.BackupError, msg=bad):
                backup.parse_backup(bad)

    def test_rejects_release_zip_and_foreign_zip(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("pi-dashboard/server.py", "x")
            zf.writestr("pi-dashboard/config.example.json", "{}")
        with self.assertRaisesRegex(backup.BackupError, "not a Pi Dashboard backup"):
            backup.parse_backup(buf.getvalue())

    def test_detects_damaged_data_file(self) -> None:
        damaged = self._rezip(lambda n, b: (n, b"TAMPERED") if n.endswith("one.jpg") else (n, b))
        # stored uncompressed? zipfile rewrites; checksum in FILES no longer matches
        with self.assertRaisesRegex(backup.BackupError, "damaged"):
            backup.parse_backup(damaged)

    def test_rejects_path_traversal_symlinks_and_newer_format(self) -> None:
        evil = self._rezip(lambda n, b: ("../evil.txt", b) if n == "FILES" else (n, b))
        with self.assertRaisesRegex(backup.BackupError, "unsafe path"):
            backup.parse_backup(evil)
        newer = self._rezip(
            lambda n, b: (n, json.dumps({"format": backup.FORMAT, "format_version": 99}).encode()) if n == "manifest.json" else (n, b)
        )
        with self.assertRaisesRegex(backup.BackupError, "newer"):
            backup.parse_backup(newer)
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(self.data)) as src, zipfile.ZipFile(buf, "w") as zf:
            for info in src.infolist():
                zf.writestr(info.filename, src.read(info))
            link = zipfile.ZipInfo("photos/link.jpg")
            link.external_attr = 0o120777 << 16
            zf.writestr(link, "/etc/passwd")
        with self.assertRaisesRegex(backup.BackupError, "symbolic links"):
            backup.parse_backup(buf.getvalue())

    def test_summary_reports_contents_and_new_defaults(self) -> None:
        parsed = backup.parse_backup(self.data)
        parsed["config"].pop("layout", None)
        s = backup.summarize(parsed, server.default_config(), {"settings_password": "x"}, server.deep_merge)
        self.assertEqual(s["calendars"], 2)
        self.assertEqual(s["calendar_files"], 1)
        self.assertEqual(s["photo_files"], 2)
        self.assertTrue(s["current_password_set"])
        self.assertIn("layout", s["filled_from_defaults"])


class RestoreFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = make_install(self.base / "old")
        self.data, _ = backup.build_backup(self.src / "config.json", "1.4.1", include_photos=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fresh_install_gets_calendars_and_photos_back(self) -> None:
        fresh = self.base / "new" / "pi-dashboard"
        (fresh / "calendars").mkdir(parents=True)
        (fresh / "photos").mkdir()
        (fresh / "config.json").write_text("{}")
        parsed = backup.parse_backup(self.data)
        merged = server.deep_merge(server.default_config(), parsed["config"])
        res = backup.plan_and_apply_files(parsed, merged, fresh)
        self.assertEqual((fresh / "calendars" / "family.ics").read_text(), ICS_A)
        self.assertEqual((fresh / "photos" / "one.jpg").read_bytes(), b"\xff\xd8PHOTO-ONE")
        self.assertEqual((fresh / "photos" / "two.png").read_bytes(), b"\x89PNGPHOTO-TWO")
        self.assertTrue(any("restored" in r["action"] for r in res))

    def test_existing_different_file_is_kept_and_backup_saved_alongside(self) -> None:
        fresh = self.base / "new2" / "pi-dashboard"
        (fresh / "calendars").mkdir(parents=True)
        (fresh / "photos").mkdir()
        (fresh / "calendars" / "family.ics").write_text(ICS_B)  # different content
        (fresh / "photos" / "one.jpg").write_bytes(b"OTHER-PHOTO")
        parsed = backup.parse_backup(self.data)
        merged = server.deep_merge(server.default_config(), parsed["config"])
        backup.plan_and_apply_files(parsed, merged, fresh)
        self.assertEqual((fresh / "calendars" / "family.ics").read_text(), ICS_B)  # untouched
        self.assertEqual((fresh / "calendars" / "family-2.ics").read_text(), ICS_A)
        self.assertEqual(merged["calendars"][0]["url"], "calendars/family-2.ics")  # config repointed
        self.assertEqual((fresh / "photos" / "one.jpg").read_bytes(), b"OTHER-PHOTO")
        self.assertEqual((fresh / "photos" / "one-2.jpg").read_bytes(), b"\xff\xd8PHOTO-ONE")

    def test_identical_existing_file_is_left_alone(self) -> None:
        parsed = backup.parse_backup(self.data)
        merged = server.deep_merge(server.default_config(), parsed["config"])
        res = backup.plan_and_apply_files(parsed, merged, self.src)
        self.assertTrue(all("already present" in r["action"] for r in res), res)
        self.assertEqual(sorted(p.name for p in (self.src / "calendars").iterdir()), ["family.ics"])

    def test_absolute_path_outside_install_is_redirected_inside(self) -> None:
        cfg = json.loads((self.src / "config.json").read_text())
        outside = self.base / "elsewhere" / "cal.ics"
        outside.parent.mkdir()
        outside.write_text(ICS_A)
        cfg["calendars"][0]["url"] = str(outside)
        (self.src / "config.json").write_text(json.dumps(cfg))
        data, _ = backup.build_backup(self.src / "config.json", "1.4.1")
        parsed = backup.parse_backup(data)
        target = self.base / "fresh" / "pi-dashboard"
        target.mkdir(parents=True)
        notes = backup.redirect_outside_paths(parsed, target)
        self.assertEqual(len(notes), 1)
        self.assertEqual(parsed["config"]["calendars"][0]["url"], "calendars/cal.ics")
        merged = server.deep_merge(server.default_config(), parsed["config"])
        backup.plan_and_apply_files(parsed, merged, target)
        self.assertEqual((target / "calendars" / "cal.ics").read_text(), ICS_A)


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_install(Path(self.tmp.name))
        self.cfg = self.app / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_keeps_previous_and_prunes_to_limit(self) -> None:
        for i in range(14):
            server.save_config_file(self.cfg, {"n": i})
        snaps = backup.list_snapshots(self.cfg)
        self.assertEqual(len(snaps), backup.SNAPSHOT_KEEP)
        # newest snapshot is the content that was there before the last save (n=12)
        newest = json.loads((backup.snapshot_dir(self.cfg) / snaps[0]["name"]).read_text())
        self.assertEqual(newest["n"], 12)
        self.assertEqual(json.loads(self.cfg.read_text())["n"], 13)

    def test_identical_repeat_is_not_snapshotted_twice(self) -> None:
        server.save_config_file(self.cfg, {"n": 1})
        backup.snapshot_current(self.cfg)  # records the current settings once
        before = len(backup.list_snapshots(self.cfg))
        backup.snapshot_current(self.cfg)
        self.assertEqual(len(backup.list_snapshots(self.cfg)), before)

    def test_snapshot_names_are_validated(self) -> None:
        for bad in ("../config.json", "config.json", "", "config-1.json", "/etc/passwd"):
            with self.assertRaises(backup.BackupError):
                backup.read_snapshot(self.cfg, bad)

    def test_snapshots_survive_software_updates(self) -> None:
        names = updater.preserve_names(self.app, {})
        self.assertIn(".snapshots", names)
        self.assertTrue(updater.is_preserved(".snapshots/config-20260101-000000.json", names))


def multipart(fields: dict[str, tuple[str | None, bytes]]) -> tuple[bytes, str]:
    boundary = "----pdboundary123"
    out = io.BytesIO()
    for name, (filename, data) in fields.items():
        out.write(f"--{boundary}\r\n".encode())
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disp += f'; filename="{filename}"'
        out.write((disp + "\r\n\r\n").encode())
        out.write(data)
        out.write(b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


class BackupEndpointTests(unittest.TestCase):
    HDR = {"X-Requested-With": "PiDashboard"}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_install(Path(self.tmp.name))
        self.cfg_path = self.app / "config.json"
        self._warm = server.warm_caches
        server.warm_caches = lambda dash: None
        self.start({})

    def start(self, extra: dict) -> None:
        if hasattr(self, "httpd"):
            self.stop()
        cfg = json.loads(self.cfg_path.read_text())
        cfg.update(extra)
        self.cfg_path.write_text(json.dumps(cfg))
        dash = server.Dashboard(server.load_config(self.cfg_path), self.cfg_path)
        server.Handler.dashboard = dash
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def tearDown(self) -> None:
        self.stop()
        server.warm_caches = self._warm
        self.tmp.cleanup()

    def call(self, method, path, headers=None, body=None, raw=False):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body if method == "POST" else None, method=method)
        for k, v in (self.HDR if headers is None else headers).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
                return resp.status, (data if raw else json.loads(data or b"{}")), resp.headers
        except urllib.error.HTTPError as exc:
            data = exc.read()
            try:
                return exc.code, json.loads(data or b"{}"), exc.headers
            except ValueError:
                return exc.code, {}, exc.headers

    def upload(self, path, data, filename="pi-dashboard-backup.zip", headers=None):
        body, ctype = multipart({"backup": (filename, data)})
        h = dict(self.HDR if headers is None else headers)
        h["Content-Type"] = ctype
        return self.call("POST", path, h, body)

    def test_download_returns_zip_attachment(self) -> None:
        status, data, headers = self.call("POST", "/api/backup/download", {**self.HDR, "Content-Type": "application/json"}, b"{}", raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/zip")
        self.assertRegex(headers.get("Content-Disposition", ""), r'attachment; filename="pi-dashboard-backup-\d{8}\.zip"')
        self.assertEqual(backup.parse_backup(data)["config"]["timezone"], "America/Chicago")
        status, data, headers = self.call("POST", "/api/backup/download", {**self.HDR, "Content-Type": "application/json"}, b'{"include_photos": true}', raw=True)
        self.assertIn("-with-photos.zip", headers.get("Content-Disposition", ""))
        self.assertTrue(any(n.startswith("photos/") for n in zip_names(data)))

    def test_post_only_and_same_origin_and_password(self) -> None:
        for path in ("/api/backup/download", "/api/backup/inspect", "/api/backup/restore", "/api/backup/snapshots/restore"):
            status, _, headers = self.call("GET", path, {})
            self.assertEqual(status, 405, path)
            self.assertEqual(headers.get("Allow"), "POST")
        for headers in ({}, {**self.HDR, "Origin": "http://evil.example"}, {**self.HDR, "Sec-Fetch-Site": "cross-site"}):
            for path in ("/api/backup/download", "/api/backup/inspect", "/api/backup/restore", "/api/backup/snapshots/restore"):
                status, _, _ = self.call("POST", path, headers, b"{}")
                self.assertEqual(status, 403, (path, headers))
        self.start({"settings_password": "pw"})
        for method, path in (("GET", "/api/backup/snapshots"), ("POST", "/api/backup/download"), ("POST", "/api/backup/inspect"), ("POST", "/api/backup/restore")):
            status, _, _ = self.call(method, path, self.HDR, b"{}")
            self.assertEqual(status, 401, path)

    def test_inspect_then_restore_roundtrip_keeps_bak_and_snapshot(self) -> None:
        # backup from the "old" pi
        status, data, _ = self.call("POST", "/api/backup/download", {**self.HDR, "Content-Type": "application/json"}, b'{"include_photos": true}', raw=True)
        self.assertEqual(status, 200)
        # simulate reinstall: different settings, calendars and photos gone
        (self.app / "calendars" / "family.ics").unlink()
        for p in (self.app / "photos").iterdir():
            p.unlink()
        self.cfg_path.write_text(json.dumps({"timezone": "UTC", "calendars": []}))
        self.start({})

        status, info, _ = self.upload("/api/backup/inspect", data)
        self.assertEqual(status, 200, info)
        self.assertEqual(info["summary"]["calendar_files"], 1)
        self.assertEqual(info["summary"]["photo_files"], 2)
        self.assertEqual(json.loads(self.cfg_path.read_text())["timezone"], "UTC")  # inspect changes nothing

        status, res, _ = self.upload("/api/backup/restore", data)
        self.assertEqual(status, 200, res)
        restored = json.loads(self.cfg_path.read_text())
        self.assertEqual(restored["timezone"], "America/Chicago")
        self.assertEqual(len(restored["calendars"]), 2)
        self.assertIn("layout", restored)  # merged with defaults
        self.assertEqual(json.loads((self.app / "config.json.bak").read_text())["timezone"], "UTC")
        self.assertEqual((self.app / "calendars" / "family.ics").read_text(), ICS_A)
        self.assertTrue((self.app / "photos" / "one.jpg").exists())
        snaps = backup.list_snapshots(self.cfg_path)
        self.assertTrue(snaps)
        self.assertEqual(json.loads((backup.snapshot_dir(self.cfg_path) / snaps[0]["name"]).read_text())["timezone"], "UTC")

    def test_restore_rejects_bad_upload_without_changing_config(self) -> None:
        before = self.cfg_path.read_text()
        status, res, _ = self.upload("/api/backup/restore", b"not a backup")
        self.assertEqual(status, 400)
        self.assertIn("not a Pi Dashboard backup", res["error"])
        self.assertEqual(self.cfg_path.read_text(), before)
        status, res, _ = self.call("POST", "/api/backup/restore", {**self.HDR, "Content-Type": "application/json"}, b"{}")
        self.assertEqual(status, 400)

    def test_older_backup_missing_new_keys_gets_defaults(self) -> None:
        old = json.dumps({"timezone": "Europe/Paris", "calendars": []}).encode()
        status, res, _ = self.upload("/api/backup/restore", old, "config.json")
        self.assertEqual(status, 200, res)
        saved = json.loads(self.cfg_path.read_text())
        self.assertEqual(saved["timezone"], "Europe/Paris")
        for key in ("layout", "update", "greenline_trigger", "photos"):
            self.assertIn(key, saved)

    def test_snapshot_list_and_restore(self) -> None:
        server.save_config_file(self.cfg_path, {"timezone": "Asia/Tokyo", "calendars": []})
        self.start({})
        server.save_config_file(self.cfg_path, {"timezone": "UTC", "calendars": []})
        self.start({})
        status, data, _ = self.call("GET", "/api/backup/snapshots", {})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(data["snapshots"]), 1)
        target = next(s for s in data["snapshots"] if s.get("timezone") == "Asia/Tokyo")
        status, res, _ = self.call("POST", "/api/backup/snapshots/restore", {**self.HDR, "Content-Type": "application/json"}, json.dumps({"name": target["name"]}).encode())
        self.assertEqual(status, 200, res)
        self.assertEqual(json.loads(self.cfg_path.read_text())["timezone"], "Asia/Tokyo")
        status, res, _ = self.call("POST", "/api/backup/snapshots/restore", {**self.HDR, "Content-Type": "application/json"}, json.dumps({"name": "../../config.json"}).encode())
        self.assertEqual(status, 400)


class KioskGuardTests(unittest.TestCase):
    def test_second_launch_does_not_start_a_second_browser(self) -> None:
        if not shutil.which("flock"):
            self.skipTest("flock not available")
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            (d / "bin").mkdir()
            fake = d / "bin" / "chromium"
            fake.write_text("#!/bin/bash\necho BROWSER-START\nsleep 3\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{d / 'bin'}:{os.environ['PATH']}", HOME=str(d), XDG_RUNTIME_DIR=str(d),
                       URL="http://127.0.0.1:1/", KIOSK_WAIT_SECONDS="1")
            script = str(ROOT / "kiosk" / "chromium-kiosk.sh")
            first = subprocess.Popen(["bash", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(1.5)
            second = subprocess.run(["bash", script], env=env, capture_output=True, text=True, timeout=15)
            out1, _ = first.communicate(timeout=15)
            self.assertIn("BROWSER-START", out1)
            self.assertNotIn("BROWSER-START", second.stdout + second.stderr)
            self.assertIn("already running", second.stderr)
            self.assertEqual(second.returncode, 0)
            third = subprocess.run(["bash", script], env=env, capture_output=True, text=True, timeout=15)
            self.assertIn("BROWSER-START", third.stdout)  # lock released when the browser exits

    def test_lock_does_not_silence_stderr(self) -> None:
        text = (ROOT / "kiosk" / "chromium-kiosk.sh").read_text()
        for line in text.splitlines():
            if line.strip().startswith("#"):
                continue
            self.assertNotRegex(line, r"exec 9>.*2>/dev/null")


class ChromiumInstallTests(unittest.TestCase):
    def test_installer_installs_chromium_only_for_kiosk_and_falls_back(self) -> None:
        text = (ROOT / "install.sh").read_text()
        self.assertIn("ensure_chromium", text)
        self.assertIn("for pkg in chromium chromium-browser; do", text)
        self.assertIn('apt-get install -y "$pkg"', text)
        kiosk_block = text[text.index('if [[ "$DO_KIOSK" -eq 1 ]]; then\n  echo "Configuring kiosk'):]
        self.assertIn("ensure_chromium", kiosk_block)
        self.assertIn("sudo apt install -y chromium", text)  # clear manual fallback message


class NoticeTests(unittest.TestCase):
    def test_notices_for_changed_root_files_and_missing_chromium(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            app = Path(raw) / "app"
            (app / "bin").mkdir(parents=True)
            (app / "bin" / "pi-dashboard-update-helper").write_text("helper v2")
            (app / "bin" / "greenline-trigger").write_text("green v1")
            inst_helper = Path(raw) / "installed-helper"
            inst_green = Path(raw) / "installed-green"
            inst_helper.write_text("helper v1")
            inst_green.write_text("green v1")
            n = updater.install_notices(app, installed_helper=inst_helper, installed_greenline=inst_green, chromium=lambda: True)
            self.assertEqual(len(n), 1)
            self.assertIn("privileged update helper", n[0])
            self.assertIn("./install.sh --no-kiosk", n[0])
            self.assertNotIn("market-open", n[0])
            n = updater.install_notices(app, installed_helper=inst_helper, installed_greenline=inst_green, chromium=lambda: False)
            self.assertEqual(len(n), 2)
            self.assertIn("sudo apt install -y chromium", n[1])
            inst_helper.write_text("helper v2")
            self.assertEqual(updater.install_notices(app, installed_helper=inst_helper, installed_greenline=inst_green, chromium=lambda: True), [])

    def test_version_is_1_4_1(self) -> None:
        self.assertEqual(server.VERSION, "1.5.0")


if __name__ == "__main__":
    unittest.main()
