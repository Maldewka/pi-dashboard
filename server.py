#!/usr/bin/env python3
"""Pi Dashboard — a self-hosted DAKboard-style display for Raspberry Pi.

Python 3.10+ standard library only. Serves a full-screen web UI and cached
JSON APIs for calendars, weather, stocks, and photos (local folder and Google Photos shared albums).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mimetypes
import os
import posixpath
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalutil
import google_photos
import updater
import backup
import seasonal

VERSION = "1.5.1"
APP_DIR = Path(__file__).resolve().parent
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 PiDashboard/1.0"
)
PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

mimetypes.add_type("font/ttf", ".ttf")
mimetypes.add_type("font/otf", ".otf")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")

SESSION_COOKIE = "pd_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
PASSWORD_PLACEHOLDER = "********"

WMO_WEATHER = {
    0: "Clear",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm",
    99: "Thunderstorm",
}

log = logging.getLogger("pi-dashboard")
UPDATE_POST_PATHS = {"/api/update/check", "/api/update/install", "/api/update/rollback"}
BACKUP_POST_PATHS = {
    "/api/backup/download",
    "/api/backup/inspect",
    "/api/backup/restore",
    "/api/backup/snapshots/restore",
}
BACKUP_MAX_BYTES = 1024 * 1024 * 1024


def default_config() -> dict[str, Any]:
    return {
        "port": 8080,
        "bind": "0.0.0.0",
        "timezone": "America/Chicago",
        "clock_format": "12",
        "calendars": [
            {
                "name": "US Holidays",
                "url": "https://calendar.google.com/calendar/ical/en.usa%23holiday%40group.v.calendar.google.com/public/basic.ics",
                "color": "#e8b44c",
            }
        ],
        "photos": {
            "folder": "photos",
            "interval_seconds": 30,
            "cache_images": True,
            "cache_folder": "cache/google-photos",
            "album_refresh_seconds": 3600,
            "image_size": "w1920-h1080",
            "sources": [],
        },
        "weather": {
            "latitude": 41.8781,
            "longitude": -87.6298,
            "location_name": "Chicago",
            "units": "F",
        },
        "stocks": {"tickers": ["MRGE"]},
        "refresh": {
            "calendar_seconds": 900,
            "weather_seconds": 900,
            "stocks_seconds": 300,
            "photos_seconds": 60,
        },
        "calendar_days_ahead": 45,
        "calendar_days_back": 1,
        "settings_password": "",
        "greenline_trigger": {
            "enabled": False,
        },
        "update": {
            "repo": updater.DEFAULT_REPO,
            "check_daily": True,
            "preserve": [],
        },
        "layout": {
            "theme": "chalkboard",
            "font": "Architects Daughter",
            "show": {
                "clock": True,
                "photo": True,
                "weather": True,
                "calendar": True,
                "stocks": True,
            },
            "calendar_weeks": 4,
            "week_start": "sunday",
            "left_column_width_percent": 30,
            "photo_fit": "cover",
            "stocks_position": "under_clock",
            "seasonal": seasonal.default_seasonal_config(),
        },
    }


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Path) -> dict[str, Any]:
    cfg = default_config()
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            loaded = json.load(handle)
        if not isinstance(loaded, dict):
            raise ValueError("config file must contain a JSON object")
        cfg = deep_merge(cfg, loaded)
    else:
        log.warning("Config file %s not found; using built-in defaults", path)
    return cfg


def get_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        log.warning("Unknown timezone %s; falling back to America/Chicago", name)
        return ZoneInfo("America/Chicago")


def http_get(url: str, timeout: int = 20, headers: dict[str, str] | None = None) -> bytes:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


class ResourceCache:
    def __init__(self, ttl_seconds: int):
        self.ttl = max(5, int(ttl_seconds))
        self.lock = threading.Lock()
        self.fetched_at = 0.0
        self.payload: dict[str, Any] = {"ok": False, "error": "not fetched yet", "updated": None}

    def get(self, fetcher, force: bool = False) -> dict[str, Any]:
        with self.lock:
            age = time.time() - self.fetched_at
            if not force and self.fetched_at and age < self.ttl and self.payload.get("ok"):
                return dict(self.payload)
            last_good = dict(self.payload) if self.payload.get("ok") else None
        try:
            fresh = fetcher()
            fresh["ok"] = True
            if "error" not in fresh:
                fresh["error"] = None
            fresh["updated"] = datetime.now(timezone.utc).isoformat()
            fresh["stale"] = False
            with self.lock:
                self.payload = fresh
                self.fetched_at = time.time()
            return dict(fresh)
        except Exception as exc:  # noqa: BLE001 — surface any upstream failure as stale/error
            log.exception("Fetch failed: %s", exc)
            if last_good:
                stale = dict(last_good)
                stale["stale"] = True
                stale["error"] = str(exc)
                return stale
            return {
                "ok": False,
                "error": str(exc),
                "updated": None,
                "stale": False,
            }


class Dashboard:
    def __init__(self, config: dict[str, Any], config_path: Path):
        self.config_path = config_path
        self.static_dir = APP_DIR / "static"
        self.sessions: dict[str, float] = {}
        self.sessions_lock = threading.Lock()
        self.album_lock = threading.Lock()
        self.album_cache: dict[str, dict[str, Any]] = {}
        self.album_loading: set[str] = set()
        self.album_threads: dict[str, threading.Thread] = {}
        self.album_warned: set[tuple[str, str]] = set()
        self.album_url_index: dict[str, str] = {}
        self._warm_running = False
        self.apply_config(config, reset_revision=True)

    def resolve_data_dir(self, raw: str, default: str = "photos") -> Path:
        path = Path((raw or default)).expanduser()
        if not path.is_absolute():
            path = (self.config_path.parent / path).resolve()
        else:
            path = path.resolve()
        return path

    def photos_dir(self) -> Path:
        raw = (self.config.get("photos") or {}).get("folder") or "photos"
        return self.resolve_data_dir(raw, "photos")

    def photo_cache_dir(self) -> Path:
        raw = (self.config.get("photos") or {}).get("cache_folder") or "cache/google-photos"
        return self.resolve_data_dir(raw, "cache/google-photos")

    def photo_sources(self) -> list[dict[str, Any]]:
        photos = self.config.get("photos") or {}
        sources = photos.get("sources")
        if not isinstance(sources, list) or not sources:
            return [{"type": "local", "name": "Local", "folder": photos.get("folder") or "photos"}]
        out: list[dict[str, Any]] = []
        for src in sources:
            if not isinstance(src, dict):
                continue
            typ = str(src.get("type") or "").strip().lower()
            if typ in {"local", "folder", "dir"}:
                out.append(
                    {
                        "type": "local",
                        "name": str(src.get("name") or "Local"),
                        "folder": src.get("folder") or photos.get("folder") or "photos",
                    }
                )
            elif typ in {"google_shared_album", "google", "google_photos", "shared_album"}:
                url = str(src.get("url") or "").strip()
                if url:
                    out.append(
                        {
                            "type": "google_shared_album",
                            "name": str(src.get("name") or "Google Photos"),
                            "url": url,
                        }
                    )
        if not out:
            out.append({"type": "local", "name": "Local", "folder": photos.get("folder") or "photos"})
        return out

    def apply_config(self, config: dict[str, Any], reset_revision: bool = False) -> None:
        self.config = config
        self.tz = get_tz(str(config.get("timezone") or "America/Chicago"))
        refresh = config.get("refresh") or {}
        self.calendar_cache = ResourceCache(refresh.get("calendar_seconds", 900))
        self.weather_cache = ResourceCache(refresh.get("weather_seconds", 900))
        self.stocks_cache = ResourceCache(refresh.get("stocks_seconds", 300))
        self.photos_cache = ResourceCache(refresh.get("photos_seconds", 60))
        if reset_revision or not getattr(self, "config_revision", None):
            try:
                self.config_revision = int(self.config_path.stat().st_mtime * 1000)
            except OSError:
                self.config_revision = int(time.time() * 1000)
        else:
            self.config_revision = int(time.time() * 1000)

    def layout(self) -> dict[str, Any]:
        return deep_merge(default_config()["layout"], self.config.get("layout") or {})

    def calendar_window(self) -> tuple[date, date]:
        today = datetime.now(self.tz).date()
        layout = self.layout()
        weeks = max(1, min(8, int(layout.get("calendar_weeks") or 4)))
        week_start = str(layout.get("week_start") or "sunday").lower()
        if week_start.startswith("mon"):
            start = today - timedelta(days=today.weekday())
        else:
            start = today - timedelta(days=(today.weekday() + 1) % 7)
        end = start + timedelta(days=weeks * 7 - 1)
        ahead = int(self.config.get("calendar_days_ahead") or 0)
        back = int(self.config.get("calendar_days_back") or 0)
        if ahead:
            end = max(end, today + timedelta(days=ahead))
        if back:
            start = min(start, today - timedelta(days=back))
        return start, end

    def public_config(self) -> dict[str, Any]:
        photos = self.config.get("photos") or {}
        weather = self.config.get("weather") or {}
        refresh = self.config.get("refresh") or {}
        window_start, window_end = self.calendar_window()
        return {
            "version": VERSION,
            "timezone": str(self.tz),
            "clock_format": str(self.config.get("clock_format") or "12"),
            "photo_interval_seconds": int(photos.get("interval_seconds") or 30),
            "weather_location": weather.get("location_name") or "",
            "units": (weather.get("units") or "F").upper(),
            "refresh": {
                "calendar_seconds": int(refresh.get("calendar_seconds") or 900),
                "weather_seconds": int(refresh.get("weather_seconds") or 900),
                "stocks_seconds": int(refresh.get("stocks_seconds") or 300),
                "photos_seconds": int(refresh.get("photos_seconds") or 60),
            },
            "calendar_days_ahead": int(self.config.get("calendar_days_ahead") or 21),
            "layout": self.layout(),
            "seasonal": seasonal.public_state(self.layout(), str(self.tz)),
            "config_revision": self.config_revision,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
        }

    def editable_config(self) -> dict[str, Any]:
        data = json.loads(json.dumps(self.config))
        has_pw = bool(str(data.get("settings_password") or "").strip())
        data["settings_password"] = PASSWORD_PLACEHOLDER if has_pw else ""
        data["settings_password_set"] = has_pw
        data["layout"] = self.layout()
        return data

    def password_configured(self) -> bool:
        return bool(str(self.config.get("settings_password") or "").strip())

    def check_password(self, password: str) -> bool:
        expected = str(self.config.get("settings_password") or "")
        if not expected:
            return True
        return secrets.compare_digest(str(password or ""), expected)

    def issue_session(self) -> str:
        token = secrets.token_urlsafe(32)
        with self.sessions_lock:
            self.sessions[token] = time.time() + SESSION_TTL_SECONDS
        return token

    def revoke_session(self, token: str) -> None:
        with self.sessions_lock:
            self.sessions.pop(token, None)

    def valid_session(self, token: str) -> bool:
        if not token:
            return False
        with self.sessions_lock:
            expiry = self.sessions.get(token)
            if expiry and expiry > time.time():
                return True
            self.sessions.pop(token, None)
            return False

    def resolve_path(self, raw: str) -> Path:
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            path = (self.config_path.parent / path).resolve()
        return path

    def read_calendar_source(self, source: str) -> str:
        source = (source or "").strip()
        if source.lower().startswith("webcal://"):
            # Apple/iCloud and Outlook share links use webcal://; fetch them over https.
            source = "https://" + source[len("webcal://"):]
        if source.startswith("http://") or source.startswith("https://"):
            return http_get(source, timeout=25).decode("utf-8", errors="replace")
        path = self.resolve_path(source)
        if not path.is_file():
            raise FileNotFoundError(f"calendar file not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")

    def fetch_calendar(self) -> dict[str, Any]:
        window_start, window_end = self.calendar_window()
        calendars = self.config.get("calendars") or []
        events: list[dict[str, Any]] = []
        errors: list[str] = []
        for cal in calendars:
            if not isinstance(cal, dict):
                continue
            source = (cal.get("url") or cal.get("file") or "").strip()
            if not source:
                continue
            name = cal.get("name") or "Calendar"
            color = cal.get("color") or "#89a8d4"
            try:
                raw = self.read_calendar_source(source)
                for occ in icalutil.expand_calendar(raw, window_start, window_end, self.tz):
                    events.append(icalutil.occurrence_to_json(occ, self.tz, color, name))
            except Exception as exc:  # noqa: BLE001
                log.exception("Calendar '%s' failed", name)
                errors.append(f"{name}: {exc}")

        def sort_key(ev: dict[str, Any]):
            if ev.get("all_day"):
                return (ev["start"], "0", ev.get("summary") or "")
            return (ev.get("start_iso") or ev["start"], "1", ev.get("summary") or "")

        events.sort(key=sort_key)
        return {
            "events": events,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "errors": errors,
        }

    def fetch_weather(self) -> dict[str, Any]:
        weather = self.config.get("weather") or {}
        lat = float(weather["latitude"])
        lon = float(weather["longitude"])
        units = str(weather.get("units") or "F").upper()
        imperial = units != "C"
        params = {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m,precipitation,is_day",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
            "forecast_days": "6",
            "timezone": str(self.tz),
            "temperature_unit": "fahrenheit" if imperial else "celsius",
            "wind_speed_unit": "mph" if imperial else "kmh",
            "precipitation_unit": "inch" if imperial else "mm",
        }
        url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
        data = json.loads(http_get(url, timeout=15).decode("utf-8"))
        current = data.get("current") or {}
        daily = data.get("daily") or {}
        code = current.get("weather_code")
        forecast = []
        dates = daily.get("time") or []
        for i, day in enumerate(dates):
            forecast.append(
                {
                    "date": day,
                    "high": daily.get("temperature_2m_max", [None])[i] if i < len(daily.get("temperature_2m_max") or []) else None,
                    "low": daily.get("temperature_2m_min", [None])[i] if i < len(daily.get("temperature_2m_min") or []) else None,
                    "weather_code": daily.get("weather_code", [None])[i] if i < len(daily.get("weather_code") or []) else None,
                    "condition": WMO_WEATHER.get(
                        daily.get("weather_code", [None])[i] if i < len(daily.get("weather_code") or []) else None,
                        "Unknown",
                    ),
                    "precip_probability": daily.get("precipitation_probability_max", [None])[i]
                    if i < len(daily.get("precipitation_probability_max") or [])
                    else None,
                }
            )
        return {
            "location": weather.get("location_name") or f"{lat:.2f}, {lon:.2f}",
            "units": "F" if imperial else "C",
            "current": {
                "temperature": current.get("temperature_2m"),
                "feels_like": current.get("apparent_temperature"),
                "humidity": current.get("relative_humidity_2m"),
                "wind_speed": current.get("wind_speed_10m"),
                "wind_direction": current.get("wind_direction_10m"),
                "precipitation": current.get("precipitation"),
                "is_day": current.get("is_day"),
                "weather_code": code,
                "condition": WMO_WEATHER.get(code, "Unknown"),
                "time": current.get("time"),
            },
            "daily": forecast,
        }

    def fetch_stocks(self) -> dict[str, Any]:
        tickers = (self.config.get("stocks") or {}).get("tickers") or []
        quotes: list[dict[str, Any]] = []
        errors: list[str] = []

        def one(ticker: str) -> dict[str, Any]:
            ticker = str(ticker).strip()
            if not ticker:
                raise ValueError("empty ticker")
            failures: list[str] = []
            for label, fetcher in (
                ("Yahoo", fetch_yahoo_quote),
                ("Nasdaq", fetch_nasdaq_quote),
                ("Stooq", fetch_stooq_quote),
            ):
                try:
                    quote = fetcher(ticker)
                    if failures:
                        quote["warning"] = "; ".join(failures)
                    return quote
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s failed for %s: %s", label, ticker, exc)
                    failures.append(f"{label}: {exc}")
            raise RuntimeError(f"{ticker}: " + "; ".join(failures))

        # Keep Yahoo concurrency low; a burst of chart requests often returns 429.
        workers = 2 if len(tickers) > 1 else 1
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(one, ticker): ticker for ticker in tickers}
            for future in as_completed(futures):
                ticker = futures[future]
                try:
                    quotes.append(future.result())
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))
                    quotes.append(
                        {
                            "ticker": ticker,
                            "ok": False,
                            "error": str(exc),
                            "price": None,
                            "change": None,
                            "change_percent": None,
                        }
                    )

        order = {str(t).strip().upper(): i for i, t in enumerate(tickers)}
        quotes.sort(key=lambda q: order.get(str(q.get("ticker") or "").upper(), 999))
        return {"quotes": quotes, "errors": errors}

    def _album_cache_id(self, url: str) -> str:
        return hashlib.sha256(google_photos.strip_size_params(url).encode("utf-8")).hexdigest()[:20]

    def _cached_image_path(self, cache_id: str) -> Path | None:
        folder = self.photo_cache_dir()
        if not folder.is_dir():
            return None
        for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            path = folder / f"{cache_id}{ext}"
            if path.is_file() and path.stat().st_size > 0:
                return path
        return None

    def ensure_cached_image(self, cache_id: str) -> Path | None:
        existing = self._cached_image_path(cache_id)
        if existing is not None:
            return existing
        with self.album_lock:
            remote = self.album_url_index.get(cache_id)
        if not remote:
            sidecar = self.photo_cache_dir() / f"{cache_id}.url"
            if sidecar.is_file():
                remote = sidecar.read_text(encoding="utf-8").strip()
        if not remote:
            return None
        folder = self.photo_cache_dir()
        folder.mkdir(parents=True, exist_ok=True)
        raw = http_get(remote, timeout=25)
        if raw.startswith(b"\x89PNG"):
            ext = ".png"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            ext = ".webp"
        elif raw.startswith(b"GIF8"):
            ext = ".gif"
        else:
            ext = ".jpg"
        dest = folder / f"{cache_id}{ext}"
        tmp = folder / f"{cache_id}.tmp"
        tmp.write_bytes(raw)
        tmp.replace(dest)
        (folder / f"{cache_id}.url").write_text(remote, encoding="utf-8")
        return dest

    def _warm_album_images(self, records: list[dict[str, Any]], size: str) -> None:
        needed = []
        for rec in records:
            url = rec.get("url") or ""
            if not url:
                continue
            cache_id = self._album_cache_id(url)
            with self.album_lock:
                self.album_url_index[cache_id] = google_photos.with_size(url, size)
            if self._cached_image_path(cache_id) is None:
                needed.append(cache_id)
        if not needed:
            return
        with self.album_lock:
            if self._warm_running:
                return
            self._warm_running = True

        def run() -> None:
            try:
                for cache_id in needed:
                    try:
                        self.ensure_cached_image(cache_id)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Album image cache failed for %s: %s", cache_id, exc)
            finally:
                with self.album_lock:
                    self._warm_running = False

        threading.Thread(target=run, daemon=True, name="photo-cache").start()

    def get_shared_album(self, url: str, force: bool = False, wait: bool = False) -> dict[str, Any]:
        """Return the cached full album list, refreshing it in the background when stale.

        The slideshow polls /api/photos, so this never blocks on paging through a
        large album: a background thread loads every page and swaps the list in
        when done.  ``wait=True`` (settings Test album) blocks until it finishes.
        """
        photos_cfg = self.config.get("photos") or {}
        ttl = max(60, int(photos_cfg.get("album_refresh_seconds") or 3600))
        size = str(photos_cfg.get("image_size") or "w1920-h1080")
        thread = None
        with self.album_lock:
            entry = self.album_cache.get(url)
            fresh = bool(entry and entry.get("ok") and (time.time() - entry.get("fetched_at", 0) < ttl))
            if entry and entry.get("failed_at") and time.time() - entry["failed_at"] < min(ttl, 300):
                fresh = True  # back off after a failure instead of retrying on every poll
            running = url in self.album_loading
            if (force or not fresh) and not running:
                self.album_loading.add(url)
                thread = threading.Thread(target=self._load_full_album, args=(url, size), daemon=True, name="album-load")
                self.album_threads[url] = thread
            elif wait and running:
                thread = self.album_threads.get(url)
        if thread is not None:
            if thread.ident is None:
                thread.start()
            if wait:
                thread.join()
        with self.album_lock:
            entry = self.album_cache.get(url)
            loading = url in self.album_loading
            if entry is not None:
                out = dict(entry)
                out["loading"] = loading
                return out
        return {
            "ok": True,
            "error": None,
            "title": "",
            "photos": [],
            "count": 0,
            "fetched_at": 0,
            "url": url,
            "stale": False,
            "loading": loading,
            "complete": False,
            "warning": None,
        }

    def _publish_partial_album(self, url: str, first: dict[str, Any], size: str) -> None:
        """Show the first page right away while the remaining pages load."""
        with self.album_lock:
            old = self.album_cache.get(url)
            if old and old.get("ok") and len(old.get("photos") or []) >= len(first.get("photos") or []):
                return
            self.album_cache[url] = {
                "ok": True, "error": None, "title": first.get("title") or "",
                "photos": list(first.get("photos") or []), "count": len(first.get("photos") or []),
                "fetched_at": 0, "url": url, "stale": False, "complete": False,
                "warning": None, "partial": True,
            }
            for rec in first.get("photos") or []:
                self.album_url_index[self._album_cache_id(rec["url"])] = google_photos.with_size(rec["url"], size)

    def _load_full_album(self, url: str, size: str) -> None:
        try:
            try:
                result = google_photos.fetch_full_shared_album(
                    url, on_first_page=lambda first: self._publish_partial_album(url, first, size)
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Google Photos album failed (%s): %s", url, exc)
                with self.album_lock:
                    old = self.album_cache.get(url)
                    if old and old.get("ok") and old.get("photos"):
                        old = dict(old)
                        old["error"] = str(exc)
                        old["stale"] = True
                        old["failed_at"] = time.time()
                        self.album_cache[url] = old
                    else:
                        self.album_cache[url] = {
                            "ok": False, "error": str(exc), "title": "", "photos": [], "count": 0,
                            "fetched_at": time.time(), "failed_at": time.time(), "url": url, "stale": False,
                            "complete": False, "warning": None,
                        }
                return
            warning = result.get("warning")
            if warning:
                key = (url, warning)
                if key not in self.album_warned:
                    self.album_warned.add(key)
                    log.warning("Google Photos album %s: %s", url, warning)
            else:
                log.info(
                    "Google Photos album %s: %d photos in %d page(s)",
                    url, int(result.get("count") or 0), int(result.get("pages") or 1),
                )
            entry = {
                "ok": True,
                "error": None,
                "title": result.get("title") or "",
                "photos": result.get("photos") or [],
                "count": int(result.get("count") or 0),
                "fetched_at": time.time(),
                "url": url,
                "stale": False,
                "complete": bool(result.get("complete")),
                "pages": int(result.get("pages") or 1),
                "announced_total": result.get("announced_total"),
                "warning": warning,
            }
            with self.album_lock:
                old = self.album_cache.get(url)
                # Never replace a bigger earlier list with a smaller partial one
                if warning and old and old.get("ok") and len(old.get("photos") or []) > len(entry["photos"]):
                    old = dict(old)
                    old["warning"] = warning
                    old["fetched_at"] = time.time()
                    entry = old
                self.album_cache[url] = entry
                for rec in entry["photos"]:
                    cache_id = self._album_cache_id(rec["url"])
                    self.album_url_index[cache_id] = google_photos.with_size(rec["url"], size)
        finally:
            with self.album_lock:
                self.album_loading.discard(url)
                self.album_threads.pop(url, None)
            # The /api/photos response is cached; rebuild it so the new album list shows up.
            try:
                self.photos_cache.fetched_at = 0
            except AttributeError:
                pass

    def fetch_photos(self) -> dict[str, Any]:
        photos_cfg = self.config.get("photos") or {}
        cache_images = bool(photos_cfg.get("cache_images", True))
        size = str(photos_cfg.get("image_size") or "w1920-h1080")
        files: list[dict[str, Any]] = []
        errors: list[str] = []
        sources_out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for src in self.photo_sources():
            if src["type"] == "local":
                folder = self.resolve_data_dir(src["folder"], "photos")
                info: dict[str, Any] = {
                    "type": "local",
                    "name": src["name"],
                    "folder": str(folder),
                    "count": 0,
                    "error": None,
                }
                if not folder.is_dir():
                    info["error"] = f"Photo folder not found: {folder}"
                    errors.append(info["error"])
                else:
                    for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
                        if path.is_file() and path.suffix.lower() in PHOTO_EXTENSIONS and not path.name.startswith("."):
                            files.append(
                                {
                                    "name": path.name,
                                    "url": "/photos/" + urllib.parse.quote(path.name),
                                    "source": src["name"],
                                    "source_type": "local",
                                }
                            )
                            info["count"] += 1
                sources_out.append(info)
                continue

            album = self.get_shared_album(src["url"])
            label = src["name"] or album.get("title") or "Google Photos"
            info = {
                "type": "google_shared_album",
                "name": label,
                "url": src["url"],
                "title": album.get("title") or "",
                "count": 0,
                "error": album.get("error"),
                "stale": bool(album.get("stale")),
                "warning": album.get("warning"),
                "loading": bool(album.get("loading")),
            }
            if album.get("error") and not album.get("photos"):
                errors.append(f"{label}: {album['error']}")
            elif album.get("error"):
                errors.append(f"{label} (using cached list): {album['error']}")
            for rec in album.get("photos") or []:
                base = rec.get("url") or ""
                if not base or base in seen:
                    continue
                seen.add(base)
                cache_id = self._album_cache_id(base)
                remote = google_photos.with_size(base, size)
                cached = self._cached_image_path(cache_id) if cache_images else None
                if cache_images:
                    url = "/album-cache/" + (cached.name if cached is not None else cache_id)
                else:
                    url = remote
                files.append(
                    {
                        "name": f"{label}/{cache_id}",
                        "url": url,
                        "source": label,
                        "source_type": "google_shared_album",
                        "width": rec.get("width"),
                        "height": rec.get("height"),
                    }
                )
                info["count"] += 1
            sources_out.append(info)
            # Images are cached on demand by /album-cache/ when the slideshow shows
            # them, so a 20k-photo album never downloads every image up front.

        return {
            "photos": files,
            "folder": str(self.photos_dir()),
            "sources": sources_out,
            "error": "; ".join(errors) if errors else None,
        }

    def photos_summary(self) -> dict[str, Any]:
        """Compact per-source summary for the settings page.

        No photo list and no image URLs, so the settings page never downloads
        thumbnails of a large album.  Counts come from the cached album list;
        if the album is not loaded yet this starts the usual background load
        (metadata only, no images).
        """
        sources_out: list[dict[str, Any]] = []
        total = 0
        default_dir = self.photos_dir().resolve()
        for src in self.photo_sources():
            if src["type"] == "local":
                folder = self.resolve_data_dir(src["folder"], "photos")
                info: dict[str, Any] = {
                    "type": "local",
                    "name": src["name"],
                    "folder": src["folder"],
                    "count": 0,
                    "error": None,
                    "files": [],
                    "deletable": folder.resolve() == default_dir,
                }
                if not folder.is_dir():
                    info["error"] = f"Photo folder not found: {folder}"
                else:
                    for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
                        if path.is_file() and path.suffix.lower() in PHOTO_EXTENSIONS and not path.name.startswith("."):
                            info["files"].append(path.name)
                    info["count"] = len(info["files"])
                sources_out.append(info)
                total += info["count"]
                continue
            album = self.get_shared_album(src["url"])
            label = src["name"] or album.get("title") or "Google Photos"
            count = len(album.get("photos") or [])
            info = {
                "type": "google_shared_album",
                "name": label,
                "url": src["url"],
                "title": album.get("title") or "",
                "count": count,
                "error": album.get("error"),
                "stale": bool(album.get("stale")),
                "warning": album.get("warning"),
                "loading": bool(album.get("loading")),
            }
            sources_out.append(info)
            total += count
        return {"sources": sources_out, "total": total}


def fetch_yahoo_quote(ticker: str) -> dict[str, Any]:
    symbol = ticker.replace(".", "-") if ticker.count(".") == 1 and not ticker.startswith("^") else ticker
    last_err: Exception | None = None
    payload = None
    headers = {"Accept": "application/json", "Accept-Language": "en-US,en;q=0.9"}
    urls = []
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        urls.append(f"https://{host}/v8/finance/chart/" + urllib.parse.quote(symbol) + "?interval=1d&range=5d")
        urls.append(f"https://{host}/v7/finance/spark?symbols=" + urllib.parse.quote(symbol) + "&range=5d&interval=1d")
    for attempt in range(3):
        for url in urls:
            try:
                raw = http_get(url, timeout=12, headers=headers)
                payload = json.loads(raw.decode("utf-8"))
                last_err = None
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                continue
        if payload is not None:
            break
        if last_err and "429" in str(last_err) and attempt < 2:
            time.sleep(1.2 * (attempt + 1))
    if payload is None:
        raise RuntimeError(str(last_err) if last_err else "Yahoo request failed")
    result = ((payload.get("chart") or {}).get("result") or [None])[0]
    if not result:
        spark = (payload.get("spark") or {}).get("result") or []
        for item in spark:
            responses = item.get("response") or []
            if responses:
                result = responses[0]
                break
    if not result:
        err = ((payload.get("chart") or {}).get("error") or {}).get("description") or "no Yahoo quote result"
        raise RuntimeError(err)
    meta = result.get("meta") or {}
    price = meta.get("regularMarketPrice")
    # chartPreviousClose is the close before the requested range, not yesterday.
    prev = meta.get("regularMarketPreviousClose") or meta.get("previousClose")
    change = meta.get("regularMarketChange")
    change_pct = meta.get("regularMarketChangePercent")
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    closes = [c for c in closes if c is not None]
    if price is None and closes:
        price = closes[-1]
    if prev is None and len(closes) >= 2:
        prev = closes[-2]
    if prev is None:
        prev = meta.get("chartPreviousClose")
    if price is None:
        raise RuntimeError("no price in Yahoo response")
    if change is None and prev not in (None, 0):
        change = price - prev
    if change_pct is None and prev not in (None, 0) and change is not None:
        change_pct = (change / prev) * 100
    return {
        "ticker": meta.get("symbol") or ticker,
        "name": meta.get("shortName") or meta.get("longName") or ticker,
        "currency": meta.get("currency") or "USD",
        "price": price,
        "previous_close": prev,
        "change": change,
        "change_percent": change_pct,
        "source": "yahoo",
        "ok": True,
    }



def _parse_market_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().replace(",", "").replace("$", "").replace("%", "").replace("+", "")
    if not text or text.upper() in {"N/A", "NA", "--", "—"}:
        return None
    return float(text)


def fetch_nasdaq_quote(ticker: str) -> dict[str, Any]:
    symbol = ticker.strip().lstrip("^").upper()
    if symbol.endswith(".US"):
        symbol = symbol[:-3]
    last_err: Exception | None = None
    payload = None
    data: dict[str, Any] = {}
    primary: dict[str, Any] = {}
    for asset in ("stocks", "etf", "index"):
        url = (
            "https://api.nasdaq.com/api/quote/"
            + urllib.parse.quote(symbol)
            + "/info?assetclass="
            + asset
        )
        try:
            raw = http_get(
                url,
                timeout=12,
                headers={
                    "Accept": "application/json",
                    "Referer": "https://www.nasdaq.com/",
                    "Origin": "https://www.nasdaq.com",
                },
            )
            payload = json.loads(raw.decode("utf-8"))
            status = (payload.get("status") or {}).get("rCode")
            if status and int(status) >= 400:
                raise RuntimeError(f"Nasdaq rCode {status} for {symbol} ({asset})")
            data = payload.get("data") or {}
            primary = data.get("primaryData") or {}
            if not primary.get("lastSalePrice"):
                raise RuntimeError(f"no Nasdaq price for {symbol} ({asset})")
            last_err = None
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            payload = None
            continue
    if payload is None:
        raise RuntimeError(str(last_err) if last_err else "Nasdaq request failed")
    price = _parse_market_number(primary.get("lastSalePrice"))
    change = _parse_market_number(primary.get("netChange"))
    change_pct = _parse_market_number(primary.get("percentageChange"))
    if price is None:
        raise RuntimeError(f"unparseable Nasdaq price for {symbol}")
    prev = price - change if change is not None else None
    return {
        "ticker": data.get("symbol") or symbol,
        "name": data.get("companyName") or symbol,
        "currency": "USD",
        "price": price,
        "previous_close": prev,
        "change": change,
        "change_percent": change_pct,
        "source": "nasdaq",
        "ok": True,
        "as_of": primary.get("lastTradeTimestamp"),
    }


def _stooq_symbol(ticker: str) -> str:
    t = ticker.strip().lower()
    if t.startswith("^"):
        # Common index maps
        aliases = {"^gspc": "^spx", "^dji": "^dji", "^ixic": "^ndq", "^spy": "spy.us"}
        return aliases.get(t, t)
    if "." in t:
        return t
    return t + ".us"


def fetch_stooq_quote(ticker: str) -> dict[str, Any]:
    symbol = _stooq_symbol(ticker)
    url = "https://stooq.com/q/d/l/?s=" + urllib.parse.quote(symbol) + "&i=d"
    raw = http_get(url, timeout=12).decode("utf-8", errors="replace").strip()
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) < 2 or "Date" not in lines[0]:
        raise RuntimeError(f"unexpected Stooq response for {symbol}")
    rows = []
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 5:
            continue
        try:
            close = float(parts[4])
        except ValueError:
            continue
        rows.append((parts[0], close))
    if not rows:
        raise RuntimeError(f"no Stooq rows for {symbol}")
    last_date, price = rows[-1]
    prev = rows[-2][1] if len(rows) >= 2 else None
    change = None if prev is None else price - prev
    change_pct = None if prev in (None, 0) or change is None else (change / prev) * 100
    return {
        "ticker": ticker.upper(),
        "name": ticker.upper(),
        "currency": "USD",
        "price": price,
        "previous_close": prev,
        "change": change,
        "change_percent": change_pct,
        "as_of": last_date,
        "source": "stooq",
        "ok": True,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"PiDashboard/{VERSION}"
    dashboard: Dashboard

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        cache: str = "no-store",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(
        self,
        status: int,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers=headers)

    def _read_body(self, limit: int = MAX_UPLOAD_BYTES) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ValueError("request too large")
        return self.rfile.read(length) if length else b""

    def _session_token(self) -> str:
        cookie = SimpleCookie()
        raw = self.headers.get("Cookie") or ""
        try:
            cookie.load(raw)
        except Exception:  # noqa: BLE001
            return ""
        if SESSION_COOKIE in cookie:
            return cookie[SESSION_COOKIE].value
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth.split(" ", 1)[1].strip()
        return ""

    def _authorized(self) -> bool:
        dash = self.dashboard
        if not dash.password_configured():
            return True
        header_pw = self.headers.get("X-Settings-Password")
        if header_pw is not None and dash.check_password(header_pw):
            return True
        return dash.valid_session(self._session_token())

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._json(401, {"ok": False, "error": "unauthorized", "auth_required": True})
        return False

    def _cookie_header(self, token: str | None, clear: bool = False) -> dict[str, str]:
        if clear or not token:
            return {"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"}
        return {
            "Set-Cookie": (
                f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}"
            )
        }

    def _safe_photo(self, rel: str) -> Path | None:
        name = posixpath.basename(urllib.parse.unquote(rel))
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            return None
        folder = self.dashboard.photos_dir().resolve()
        candidate = (folder / name).resolve()
        try:
            candidate.relative_to(folder)
        except ValueError:
            return None
        if candidate.suffix.lower() not in PHOTO_EXTENSIONS or not candidate.is_file():
            return None
        return candidate

    def _safe_album_cache(self, rel: str) -> Path | None:
        name = posixpath.basename(urllib.parse.unquote(rel))
        match = re.fullmatch(r"([a-fA-F0-9]{16,64})(?:\.(?:jpg|jpeg|png|webp|gif))?", name)
        if not match:
            return None
        cache_id = match.group(1).lower()
        try:
            path = self.dashboard.ensure_cached_image(cache_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not fetch cached album image %s: %s", cache_id, exc)
            return None
        if path is None or not path.is_file():
            return None
        folder = self.dashboard.photo_cache_dir().resolve()
        try:
            path.resolve().relative_to(folder)
        except ValueError:
            return None
        return path

    def _handle_album_test(self) -> None:
        try:
            payload = json.loads(self._read_body(limit=16_384).decode("utf-8") or "{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        url = str((payload or {}).get("url") or "").strip()
        if not url:
            self._json(400, {"ok": False, "error": "paste a Google Photos shared album link"})
            return
        try:
            google_photos.validate_album_url(url)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        result = self.dashboard.get_shared_album(url, force=True, wait=True)
        status = 200 if result.get("ok") else 502
        self._json(
            status,
            {
                "ok": bool(result.get("ok")),
                "count": int(result.get("count") or 0),
                "title": result.get("title") or "",
                "error": result.get("error"),
                "warning": result.get("warning"),
                "complete": bool(result.get("complete")),
                "pages": int(result.get("pages") or 1),
                "url": url,
            },
        )

    def _serve_static_page(self, name: str) -> None:
        path = self.dashboard.static_dir / name
        if not path.is_file():
            self._send(500, f"{name} missing".encode(), "text/plain; charset=utf-8")
            return
        self._send(200, path.read_bytes(), "text/html; charset=utf-8", "no-cache")

    def _serve_file(self, path: Path, cache: str) -> None:
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() == ".ttf":
            content_type = "font/ttf"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            if "charset" not in content_type:
                content_type += "; charset=utf-8"
        self._send(200, path.read_bytes(), content_type, cache)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        dash = self.dashboard
        if path in {"/", "/index.html"}:
            self._serve_static_page("index.html")
            return
        if path in {"/settings", "/settings.html"}:
            self._serve_static_page("settings.html")
            return
        if path == "/api/health":
            self._json(200, {"ok": True, "version": VERSION})
            return
        if path == "/api/auth":
            self._json(
                200,
                {
                    "ok": True,
                    "auth_required": dash.password_configured(),
                    "authorized": self._authorized(),
                },
            )
            return
        if path == "/api/config":
            self._json(200, {"ok": True, **dash.public_config()})
            return
        if path == "/api/settings":
            if not self._require_auth():
                return
            self._json(200, {"ok": True, "config": dash.editable_config(), "public": dash.public_config()})
            return
        if path == "/api/update/status":
            if not self._require_auth():
                return
            self._json(200, {"ok": True, **updater.build_status(APP_DIR, dash.config, VERSION)})
            return
        if path in UPDATE_POST_PATHS or path in BACKUP_POST_PATHS:
            self._json(405, {"ok": False, "error": "use POST"}, headers={"Allow": "POST"})
            return
        if path == "/api/backup/snapshots":
            if not self._require_auth():
                return
            self._json(200, {"ok": True, "snapshots": backup.list_snapshots(dash.config_path)})
            return
        if path == "/api/geocode":
            if not self._require_auth():
                return
            q = (query.get("q") or query.get("name") or [""])[0].strip()
            if len(q) < 2:
                self._json(400, {"ok": False, "error": "type at least 2 characters"})
                return
            try:
                url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode(
                    {"name": q, "count": 8, "language": "en", "format": "json"}
                )
                data = json.loads(http_get(url, timeout=12).decode("utf-8"))
                results = []
                for item in data.get("results") or []:
                    results.append(
                        {
                            "name": item.get("name"),
                            "admin1": item.get("admin1"),
                            "country": item.get("country"),
                            "latitude": item.get("latitude"),
                            "longitude": item.get("longitude"),
                            "timezone": item.get("timezone"),
                            "label": ", ".join(
                                str(part)
                                for part in (item.get("name"), item.get("admin1"), item.get("country"))
                                if part
                            ),
                        }
                    )
                self._json(200, {"ok": True, "results": results})
            except Exception as exc:  # noqa: BLE001
                log.exception("geocode failed")
                self._json(502, {"ok": False, "error": str(exc)})
            return
        if path == "/api/calendar":
            self._json(200, dash.calendar_cache.get(dash.fetch_calendar))
            return
        if path == "/api/weather":
            self._json(200, dash.weather_cache.get(dash.fetch_weather))
            return
        if path == "/api/stocks":
            self._json(200, dash.stocks_cache.get(dash.fetch_stocks))
            return
        if path == "/api/photos":
            self._json(200, dash.photos_cache.get(dash.fetch_photos))
            return
        if path == "/api/photos/summary":
            self._json(200, dash.photos_summary())
            return
        if path.startswith("/photos/"):
            photo = self._safe_photo(path[len("/photos/") :])
            if photo is None:
                self._json(404, {"ok": False, "error": "photo not found"})
                return
            self._serve_file(photo, "public, max-age=3600")
            return
        if path.startswith("/album-cache/"):
            cached = self._safe_album_cache(path[len("/album-cache/") :])
            if cached is None:
                self._json(404, {"ok": False, "error": "cached photo not found"})
                return
            self._serve_file(cached, "public, max-age=86400")
            return
        if path.startswith("/static/"):
            rel = posixpath.normpath(path[len("/static/") :]).lstrip("/")
            target = (dash.static_dir / rel).resolve()
            try:
                target.relative_to(dash.static_dir.resolve())
            except ValueError:
                self._json(404, {"ok": False, "error": "not found"})
                return
            if not target.is_file():
                self._json(404, {"ok": False, "error": "not found"})
                return
            cache = "public, max-age=86400" if target.suffix.lower() in {".ttf", ".otf", ".woff", ".woff2", ".png"} else "no-cache"
            self._serve_file(target, cache)
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path == "/api/login":
            self._handle_login()
            return
        if path == "/api/logout":
            self.dashboard.revoke_session(self._session_token())
            self._json(200, {"ok": True}, headers=self._cookie_header(None, clear=True))
            return
        if path == "/api/config":
            if not self._require_auth():
                return
            self._handle_save_config()
            return
        if path in {"/api/photos", "/api/photos/upload"}:
            if not self._require_auth():
                return
            self._handle_photo_upload()
            return
        if path == "/api/photos/test":
            if not self._require_auth():
                return
            self._handle_album_test()
            return
        if path in UPDATE_POST_PATHS:
            self._handle_update_post(path)
            return
        if path in BACKUP_POST_PATHS:
            self._handle_backup_post(path)
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not self._require_auth():
            return
        if path.startswith("/api/photos/"):
            photo = self._safe_photo(path[len("/api/photos/") :])
            if photo is None:
                self._json(404, {"ok": False, "error": "photo not found"})
                return
            try:
                photo.unlink()
            except OSError as exc:
                self._json(500, {"ok": False, "error": str(exc)})
                return
            self.dashboard.photos_cache.fetched_at = 0
            self._json(200, self.dashboard.photos_summary())
            return
        self._json(404, {"ok": False, "error": "not found"})

    def _handle_update_post(self, path: str) -> None:
        # Same protection as saving settings (password/session when one is
        # configured), plus POST-only and a same-origin check.
        if not updater.request_is_same_origin(dict(self.headers.items())):
            self._json(403, {"ok": False, "error": "cross-origin or missing X-Requested-With header"})
            return
        if not self._require_auth():
            return
        try:
            self._read_body(limit=4096)
        except ValueError:
            self._json(413, {"ok": False, "error": "request too large"})
            return
        dash = self.dashboard
        try:
            if path == "/api/update/check":
                result = updater.run_check(APP_DIR, dash.config, VERSION)
                self._json(200, {"ok": True, **updater.build_status(APP_DIR, dash.config, VERSION), "checked": result})
                return
            if path == "/api/update/install":
                result = updater.run_check(APP_DIR, dash.config, VERSION)
                if not result["update_available"]:
                    self._json(409, {"ok": False, "error": f"already up to date ({VERSION})"})
                    return
                latest = result["latest"]
                updater.queue_job(
                    APP_DIR,
                    dash.config,
                    {"action": "install", "tag": latest["tag"], "version": latest["version"], "asset": latest["asset"]},
                )
            else:
                if not updater.prev_info(APP_DIR, VERSION)["available"]:
                    self._json(409, {"ok": False, "error": "there is no previous version to roll back to"})
                    return
                updater.queue_job(APP_DIR, dash.config, {"action": "rollback"})
        except updater.UpdateError as exc:
            status = 409 if "already running" in str(exc) else 502 if "GitHub" in str(exc) or "reach" in str(exc) else 500
            self._json(status, {"ok": False, "error": str(exc)})
            return
        self._json(202, {"ok": True, "queued": True, **updater.build_status(APP_DIR, dash.config, VERSION)})

    def _guard_settings_post(self) -> bool:
        """Same protection as the update endpoints: same-origin + settings auth."""
        if not updater.request_is_same_origin(dict(self.headers.items())):
            self._json(403, {"ok": False, "error": "cross-origin or missing X-Requested-With header"})
            return False
        return self._require_auth()

    def _apply_restored_config(self, incoming: dict[str, Any]) -> dict[str, Any]:
        """Merge a backup/snapshot config over the defaults (older or newer files both work)."""
        incoming = dict(incoming)
        incoming.pop("settings_password_set", None)
        incoming.pop("ok", None)
        merged = deep_merge(default_config(), incoming)
        for key in ("calendars",):
            if key in incoming:
                merged[key] = incoming[key]
        if isinstance(incoming.get("stocks"), dict) and "tickers" in incoming["stocks"]:
            merged.setdefault("stocks", {})
            merged["stocks"]["tickers"] = incoming["stocks"]["tickers"]
        if isinstance(incoming.get("photos"), dict) and "sources" in incoming["photos"]:
            merged.setdefault("photos", {})
            merged["photos"]["sources"] = incoming["photos"]["sources"]
        return merged

    def _commit_config(self, merged: dict[str, Any]) -> None:
        save_config_file(self.dashboard.config_path, merged)  # snapshots the old one, writes .bak
        self.dashboard.apply_config(merged)
        threading.Thread(target=warm_caches, args=(self.dashboard,), daemon=True).start()

    def _handle_backup_post(self, path: str) -> None:
        if not self._guard_settings_post():
            return
        dash = self.dashboard
        try:
            body = self._read_body(limit=BACKUP_MAX_BYTES)
        except ValueError:
            self._json(413, {"ok": False, "error": "the upload is too large"})
            return
        content_type = self.headers.get("Content-Type") or ""

        if path == "/api/backup/download":
            include_photos = False
            if body:
                try:
                    include_photos = bool(json.loads(body.decode("utf-8") or "{}").get("include_photos"))
                except (ValueError, AttributeError):
                    include_photos = False
            try:
                data, manifest = backup.build_backup(dash.config_path, VERSION, include_photos=include_photos)
            except (backup.BackupError, OSError) as exc:
                self._json(500, {"ok": False, "error": f"could not build the backup: {exc}"})
                return
            name = backup.backup_filename(include_photos)
            self._send(
                200, data, "application/zip",
                headers={"Content-Disposition": f'attachment; filename="{name}"'},
            )
            return

        if path == "/api/backup/snapshots/restore":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"ok": False, "error": "invalid JSON"})
                return
            try:
                snap = backup.read_snapshot(dash.config_path, str(payload.get("name") or ""))
                merged = self._apply_restored_config(snap)
                self._commit_config(merged)
            except backup.BackupError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            except OSError as exc:
                self._json(500, {"ok": False, "error": f"could not write config: {exc}"})
                return
            self._json(200, {"ok": True, "config": dash.editable_config(), "public": dash.public_config()})
            return

        # inspect / restore: multipart upload with a "backup" file part
        if not content_type.lower().startswith("multipart/form-data"):
            self._json(400, {"ok": False, "error": "expected a file upload (multipart/form-data)"})
            return
        try:
            parts = parse_multipart(content_type, body)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        upload = next((p for p in parts if p.get("filename")), None)
        if upload is None:
            self._json(400, {"ok": False, "error": "no file was uploaded"})
            return
        try:
            parsed = backup.parse_backup(upload.get("data") or b"")
        except backup.BackupError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        summary = backup.summarize(parsed, default_config(), dash.config, deep_merge)
        if path == "/api/backup/inspect":
            self._json(200, {"ok": True, "summary": summary, "filename": upload.get("filename")})
            return

        # restore
        try:
            moved = backup.redirect_outside_paths(parsed, dash.config_path.parent)
            merged = self._apply_restored_config(parsed["config"])
            files = backup.plan_and_apply_files(parsed, merged, dash.config_path.parent)
            files.extend({"kind": "path", "value": m, "action": "redirected"} for m in moved)
            self._commit_config(merged)
        except (backup.BackupError, OSError) as exc:
            self._json(500, {"ok": False, "error": f"restore failed: {exc}"})
            return
        self._json(200, {"ok": True, "summary": summary, "files": files, "config": dash.editable_config()})

    def _handle_login(self) -> None:
        try:
            payload = json.loads(self._read_body(limit=4096).decode("utf-8") or "{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        password = str(payload.get("password") or "")
        if not self.dashboard.password_configured() or self.dashboard.check_password(password):
            token = self.dashboard.issue_session()
            self._json(200, {"ok": True, "authorized": True}, headers=self._cookie_header(token))
            return
        self._json(401, {"ok": False, "error": "wrong password", "auth_required": True})

    def _handle_save_config(self) -> None:
        try:
            payload = json.loads(self._read_body(limit=1_000_000).decode("utf-8") or "{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        incoming = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        if not isinstance(incoming, dict):
            self._json(400, {"ok": False, "error": "config must be a JSON object"})
            return
        incoming.pop("settings_password_set", None)
        incoming.pop("ok", None)
        new_password = incoming.get("settings_password")
        current_password = str(self.dashboard.config.get("settings_password") or "")
        if new_password in (None, PASSWORD_PLACEHOLDER):
            incoming["settings_password"] = current_password
        elif new_password is not None and not str(new_password).strip():
            incoming["settings_password"] = ""
        else:
            incoming["settings_password"] = str(new_password)
        merged = deep_merge(default_config(), incoming)
        # Keep user-supplied lists rather than merging leftover defaults into calendars/tickers
        if "calendars" in incoming:
            merged["calendars"] = incoming["calendars"]
        if isinstance(incoming.get("stocks"), dict) and "tickers" in incoming["stocks"]:
            merged.setdefault("stocks", {})
            merged["stocks"]["tickers"] = incoming["stocks"]["tickers"]
        if isinstance(incoming.get("photos"), dict) and "sources" in incoming["photos"]:
            merged.setdefault("photos", {})
            merged["photos"]["sources"] = incoming["photos"]["sources"]
        try:
            save_config_file(self.dashboard.config_path, merged)
        except OSError as exc:
            self._json(500, {"ok": False, "error": f"could not write config: {exc}"})
            return
        self.dashboard.apply_config(merged)
        threading.Thread(target=warm_caches, args=(self.dashboard,), daemon=True).start()
        self._json(200, {"ok": True, "config": self.dashboard.editable_config(), "public": self.dashboard.public_config()})

    def _handle_photo_upload(self) -> None:
        content_type = self.headers.get("Content-Type") or ""
        try:
            body = self._read_body()
        except ValueError as exc:
            self._json(413, {"ok": False, "error": str(exc)})
            return
        if not content_type.lower().startswith("multipart/form-data"):
            self._json(400, {"ok": False, "error": "expected multipart/form-data"})
            return
        try:
            parts = parse_multipart(content_type, body)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        folder = self.dashboard.photos_dir()
        folder.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        errors: list[str] = []
        for part in parts:
            filename = part.get("filename")
            data = part.get("data") or b""
            if not filename or not data:
                continue
            name = sanitize_filename(filename)
            suffix = Path(name).suffix.lower()
            if suffix not in PHOTO_EXTENSIONS:
                errors.append(f"{filename}: unsupported type")
                continue
            dest = unique_path(folder / name)
            try:
                dest.write_bytes(data)
                saved.append(dest.name)
            except OSError as exc:
                errors.append(f"{filename}: {exc}")
        self.dashboard.photos_cache.fetched_at = 0
        payload = self.dashboard.photos_cache.get(self.dashboard.fetch_photos, force=True)
        payload["uploaded"] = saved
        payload["errors"] = errors
        self._json(200 if saved or not errors else 400, payload)


def save_config_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        backup.snapshot_current(path)  # keep the previous settings for "restore previous"
    except OSError:
        log.warning("Could not snapshot %s before saving", path)
    if path.exists():
        bak_path = path.with_name(path.stem + ".json.bak") if path.suffix.lower() == ".json" else path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, bak_path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def sanitize_filename(name: str) -> str:
    name = posixpath.basename(name.replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name:
        name = "photo"
    return name[:80]


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    for i in range(2, 200):
        candidate = parent / f"{stem}-{i}{suffix}"
        if not candidate.exists():
            return candidate
    return parent / f"{stem}-{secrets.token_hex(4)}{suffix}"


def parse_multipart(content_type: str, body: bytes) -> list[dict[str, Any]]:
    match = re.search(r"boundary=([^;]+)", content_type, re.I)
    if not match:
        raise ValueError("missing multipart boundary")
    boundary = match.group(1).strip().strip('"').encode("utf-8")
    parts: list[dict[str, Any]] = []
    for raw in body.split(b"--" + boundary):
        chunk = raw.strip()
        if not chunk or chunk == b"--" or chunk.startswith(b"--"):
            continue
        if b"\r\n\r\n" in chunk:
            header, data = chunk.split(b"\r\n\r\n", 1)
        elif b"\n\n" in chunk:
            header, data = chunk.split(b"\n\n", 1)
        else:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        elif data.endswith(b"\n"):
            data = data[:-1]
        headers = header.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]+)"', headers)
        file_m = re.search(r'filename="([^"]*)"', headers)
        type_m = re.search(r"Content-Type:\s*([^\r\n]+)", headers, re.I)
        parts.append(
            {
                "name": name_m.group(1) if name_m else "",
                "filename": file_m.group(1) if file_m else None,
                "content_type": type_m.group(1).strip() if type_m else None,
                "data": data,
            }
        )
    return parts


def warm_caches(dash: Dashboard) -> None:
    for label, cache, fetcher in (
        ("photos", dash.photos_cache, dash.fetch_photos),
        ("weather", dash.weather_cache, dash.fetch_weather),
        ("stocks", dash.stocks_cache, dash.fetch_stocks),
        ("calendar", dash.calendar_cache, dash.fetch_calendar),
    ):
        try:
            cache.get(fetcher, force=True)
            log.info("Warmed %s cache", label)
        except Exception:  # noqa: BLE001
            log.exception("Failed to warm %s cache", label)



def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pi Dashboard — self-hosted DAKboard replacement")
    parser.add_argument(
        "--config",
        default=str(APP_DIR / "config.json"),
        help="Path to config.json (default: ./config.json next to server.py)",
    )
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    parser.add_argument("--bind", default=None, help="Override bind address")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = parse_args(argv)
    config_path = Path(args.config).expanduser().resolve()
    config = load_config(config_path)
    if args.port is not None:
        config["port"] = args.port
    if args.bind is not None:
        config["bind"] = args.bind
    dash = Dashboard(config, config_path)
    Handler.dashboard = dash
    bind = str(config.get("bind") or "0.0.0.0")
    port = int(config.get("port") or 8080)
    server = ThreadingHTTPServer((bind, port), Handler)

    def refresher() -> None:
        time.sleep(0.2)
        warm_caches(dash)

    threading.Thread(target=refresher, name="cache-warmer", daemon=True).start()
    threading.Thread(
        target=updater.daily_check_loop,
        args=(lambda: dash.config, APP_DIR, VERSION),
        kwargs={"log": log.warning},
        name="update-check",
        daemon=True,
    ).start()
    log.info("Pi Dashboard %s listening on http://%s:%s  (config: %s)", VERSION, bind, port, config_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
