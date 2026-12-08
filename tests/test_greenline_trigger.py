#!/usr/bin/env python3
"""Unit tests for bin/greenline-trigger (no live network)."""

from __future__ import annotations

import io
import re
import json
import sys
import tempfile
import unittest
import urllib.error
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

greenline = SourceFileLoader(
    "greenline_trigger", str(ROOT / "bin" / "greenline-trigger")
).load_module()


SECRET = "super-secret-token-xyz-do-not-leak"
TRIGGER_URL = greenline.DEFAULT_URL


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += float(seconds)

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"{}") -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def http_error(status: int, url: str = TRIGGER_URL) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, f"HTTP Error {status}", hdrs=None, fp=io.BytesIO(b""))


def write_files(tmpdir: Path, *, enabled: bool = True, secret: str | None = SECRET) -> tuple[Path, Path]:
    config = tmpdir / "config.json"
    config.write_text(
        json.dumps({"greenline_trigger": {"enabled": enabled}}, indent=2) + "\n",
        encoding="utf-8",
    )
    secret_path = tmpdir / "secret"
    if secret is not None:
        secret_path.write_text(secret + "\n", encoding="utf-8")
    return config, secret_path


class TriggerTests(unittest.TestCase):
    def _ctx(self, tmpdir: Path, urlopen, *, enabled: bool = True, secret: str | None = SECRET, clock: FakeClock | None = None):
        clock = clock or FakeClock()
        logs: list[str] = []
        config, secret_path = write_files(tmpdir, enabled=enabled, secret=secret)
        ctx = greenline.TriggerContext(
            config_path=config,
            secret_path=secret_path if secret is not None else (tmpdir / "missing-secret"),
            urlopen=urlopen,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            log=logs.append,
        )
        return ctx, logs, clock

    def test_success_posts_once(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append((req, timeout))
            return FakeResponse(200, b'{"ok":true}')

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(len(calls), 1)
        req, timeout = calls[0]
        self.assertEqual(timeout, 20)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, TRIGGER_URL)
        self.assertEqual(req.data, b'{"source":"deck-board-pi"}')
        self.assertEqual(req.get_header("Content-type"), "application/json")
        # urllib stores headers with header_name.title() / Header capitalization
        auth = req.get_header("Authorization") or req.headers.get("Authorization")
        self.assertEqual(auth, "Bearer " + SECRET)
        self.assertEqual(len(logs), 1)
        self.assertIn("attempt 1", logs[0])
        self.assertIn("status=200", logs[0])
        self.assertNotIn(SECRET, "\n".join(logs))

    def test_5xx_retries_then_gives_up(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            raise http_error(503)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, clock = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        # Instant failures at t=0,5,...,55 then remaining <= interval, stop.
        self.assertEqual(len(calls), 12)
        self.assertEqual(clock.t, 55.0)
        self.assertTrue(any("status=503" in line for line in logs))
        self.assertTrue(any("giving up" in line for line in logs))
        self.assertTrue(all(SECRET not in line for line in logs))

    def test_4xx_does_not_retry(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            raise http_error(404)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(logs), 1)
        self.assertIn("status=404", logs[0])
        self.assertFalse(any("giving up" in line for line in logs))

    def test_network_error_then_success(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            if len(calls) == 1:
                raise urllib.error.URLError(TimeoutError("timed out"))
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, clock = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(len(calls), 2)
        self.assertEqual(clock.t, 5.0)
        self.assertIn("error=network:", logs[0])
        self.assertIn("status=200", logs[1])
        self.assertEqual(len(logs), 2)

    def test_network_error_retries_until_window(self) -> None:
        def urlopen(req, timeout=None):
            raise urllib.error.URLError("Name or service not known")

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, clock = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        attempts = [line for line in logs if "attempt " in line]
        self.assertGreaterEqual(len(attempts), 2)
        self.assertTrue(any("giving up" in line for line in logs))
        self.assertLessEqual(clock.t, 60.0)

    def test_missing_secret(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen, secret=None)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(calls, [])
        self.assertEqual(logs, ["greenline: not configured"])

    def test_empty_secret_file_is_not_configured(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            ctx, logs, _ = self._ctx(tmp, urlopen, secret="   \n")
            # write_files wrote whitespace; read_secret should treat as missing
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(calls, [])
        self.assertEqual(logs, ["greenline: not configured"])

    def test_disabled_flag_skips_even_with_secret(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen, enabled=False)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(calls, [])
        self.assertEqual(logs, ["greenline: disabled"])

    def test_missing_config_is_treated_as_disabled(self) -> None:
        calls: list = []

        def urlopen(req, timeout=None):
            calls.append(req)
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            logs: list[str] = []
            ctx = greenline.TriggerContext(
                config_path=tmp / "nope.json",
                secret_path=tmp / "secret",
                urlopen=urlopen,
                log=logs.append,
            )
            (tmp / "secret").write_text(SECRET, encoding="utf-8")
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertEqual(calls, [])
        self.assertEqual(logs, ["greenline: disabled"])

    def test_secret_never_appears_in_logs_on_failure_or_success(self) -> None:
        # Failure path: HTTP library raises a URLError whose message includes the secret
        def urlopen_bad(req, timeout=None):
            raise urllib.error.URLError(f"proxy sent Authorization: Bearer {SECRET}")

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen_bad)
            # Force a short window so we don't loop 12 times
            ctx.retry_window = 6
            ctx.retry_interval = 5
            self.assertEqual(greenline.run_trigger(ctx), 0)

        blob = "\n".join(logs)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("Bearer ", blob)
        self.assertTrue(any("error=network:" in line for line in logs))

        def urlopen_ok(req, timeout=None):
            return FakeResponse(201)

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen_ok)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertNotIn(SECRET, "\n".join(logs))
        self.assertIn("status=201", logs[0])

    def test_always_exits_zero_on_unexpected_error(self) -> None:
        def urlopen(req, timeout=None):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as raw:
            ctx, logs, _ = self._ctx(Path(raw), urlopen)
            self.assertEqual(greenline.run_trigger(ctx), 0)

        self.assertTrue(any("unexpected error" in line for line in logs))
        self.assertNotIn(SECRET, "\n".join(logs))


class TestModeTests(unittest.TestCase):
    def test_reports_secret_no_and_404_as_reachable(self) -> None:
        logs: list[str] = []

        def urlopen(req, timeout=None):
            self.assertEqual(req.get_method(), "GET")
            self.assertFalse(req.data)
            auth = req.get_header("Authorization") or req.headers.get("Authorization")
            self.assertFalse(auth)
            raise http_error(404)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            ctx = greenline.TriggerContext(
                config_path=tmp / "config.json",
                secret_path=tmp / "missing",
                urlopen=urlopen,
                log=logs.append,
                timedatectl=lambda: "yes",
            )
            self.assertEqual(greenline.run_test(ctx), 0)

        self.assertEqual(logs[0], "secret: no")
        self.assertTrue(logs[1].startswith("endpoint: reachable"))
        self.assertIn("HTTP 404", logs[1])
        self.assertEqual(logs[2], "ntp: synchronized (yes)")
        self.assertNotIn(SECRET, "\n".join(logs))

    def test_reports_secret_yes_and_network_unreachable(self) -> None:
        logs: list[str] = []

        def urlopen(req, timeout=None):
            raise urllib.error.URLError("connection refused")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "secret").write_text(SECRET + "\n", encoding="utf-8")
            ctx = greenline.TriggerContext(
                config_path=tmp / "config.json",
                secret_path=tmp / "secret",
                urlopen=urlopen,
                log=logs.append,
                timedatectl=lambda: "no",
            )
            self.assertEqual(greenline.run_test(ctx), 0)

        self.assertEqual(logs[0], "secret: yes")
        self.assertTrue(logs[1].startswith("endpoint: unreachable"))
        self.assertEqual(logs[2], "ntp: not synchronized (no)")
        self.assertNotIn(SECRET, "\n".join(logs))

    def test_test_mode_does_not_post(self) -> None:
        methods: list[str] = []

        def urlopen(req, timeout=None):
            methods.append(req.get_method())
            return FakeResponse(200)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            ctx = greenline.TriggerContext(
                config_path=tmp / "config.json",
                secret_path=tmp / "missing",
                urlopen=urlopen,
                log=lambda _m: None,
                timedatectl=lambda: None,
            )
            greenline.run_test(ctx)

        self.assertEqual(methods, ["GET"])


class UnitFileTests(unittest.TestCase):
    def test_timer_schedule(self) -> None:
        text = (ROOT / "systemd" / "greenline-trigger.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=Mon..Fri 09:30:00 America/New_York", text)
        self.assertIn("Persistent=false", text)
        self.assertIn("AccuracySec=1s", text)
        self.assertNotIn("RandomizedDelaySec", text)

    def test_service_is_oneshot_and_does_not_put_secret_on_argv(self) -> None:
        text = (ROOT / "systemd" / "greenline-trigger.service").read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", text)
        self.assertIn("/usr/local/sbin/greenline-trigger", text)  # root-owned copy, not the user-writable folder
        self.assertNotIn("Bearer", text)
        self.assertNotIn("/etc/greenline/secret", text.split("ExecStart=")[1].splitlines()[0])



class InstallerConventionTests(unittest.TestCase):
    def test_install_script_does_not_enable_timer_or_create_secret(self) -> None:
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("greenline-trigger.timer", text)
        self.assertIn("systemd-timesyncd", text)
        self.assertIn("installer does not do this", text)
        self.assertIn("--test", text)
        # Only flag real command lines (need_sudo/systemctl at the start), not docs.
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if re.search(r"^(?:need_sudo\s+)?systemctl\s+enable(?:\s+--now)?\s+greenline-trigger", stripped):
                self.fail(f"installer enables the trigger timer: {line}")
            if re.search(r"^(?:need_sudo\s+)?(?:install|mkdir|touch|printf|cat)\b.*/etc/greenline", stripped):
                self.fail(f"installer writes the secret path: {line}")

    def test_shipped_config_flag_defaults_off(self) -> None:
        for name in ("config.json", "config.example.json"):
            data = json.loads((ROOT / name).read_text(encoding="utf-8"))
            self.assertFalse(data["greenline_trigger"]["enabled"], name)


if __name__ == "__main__":
    unittest.main()
