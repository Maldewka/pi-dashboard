#!/usr/bin/env python3
"""Seasonal themes for Pi Dashboard: date -> theme mapping (stdlib only).

``layout.seasonal.mode`` is ``"auto"`` (pick by date, the default), ``"off"``
(the default chalkboard look) or the id of one theme.

Auto priority, first match wins:
  1. holiday windows (Christmas, Halloween, Thanksgiving, July 4th,
     Valentine's, St. Patrick's, Easter), checked in the order listed in the
     config so overlaps are predictable;
  2. the meteorological seasons (winter / spring / summer / fall).

Dates are evaluated in the dashboard's configured timezone.  Holiday windows
are month-day strings and may wrap around New Year.  Thanksgiving and Easter
are computed and use day offsets.  Everything is editable in
``layout.seasonal.ranges``.
"""

from __future__ import annotations

import copy
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MODES = ("auto", "off")

# Bundled display fonts (large clock / big numbers only) and the body font
# (everything else: events, labels, weather, stocks).
DISPLAY_FONTS = {
    "Mountains of Christmas": "MountainsOfChristmas-Regular.woff2",
    "Satisfy": "Satisfy-Regular.woff2",
    "Cinzel": "Cinzel-SemiBold.woff2",
    "Bungee": "Bungee-Regular.woff2",
}
BODY_FONT = "Nunito"

# Every palette is dark with light text.  Keys:
#   bg / bg2   page background (gradient) for the chalkboard layout and glass scrim tint
#   text       primary text
#   muted      secondary text (feels-like, day names, event times)
#   accent     accent-coloured text (quotes label, seasonal headings)
#   chip       calendar event chip background (chip text is #ffffff)
#   up / down  stock change colours
#   decor      decoration colour (drawn at low opacity, kept to the edges)
#   glow       colour of the soft halo behind decorations, if any
_PALETTES: dict[str, dict[str, str]] = {
    "default":      {"bg": "#15243c", "bg2": "#1b2c46", "text": "#f3f7fb", "muted": "#c9d5e4", "accent": "#b9d0ee", "chip": "#3b5478", "up": "#9fe0c2", "down": "#f7b3b7", "decor": "#ffffff"},
    "winter":       {"bg": "#0d1b33", "bg2": "#13284a", "text": "#f4f8ff", "muted": "#cddcf2", "accent": "#bfe0ff", "chip": "#2d4a73", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#e6f2ff"},
    "christmas":    {"bg": "#0c2418", "bg2": "#123322", "text": "#fbf6ea", "muted": "#d9e3d2", "accent": "#f2cf7a", "chip": "#6e2430", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#fff4d6"},
    "valentines":   {"bg": "#2e0f20", "bg2": "#421630", "text": "#fff3f7", "muted": "#f0d2dd", "accent": "#ffc2d4", "chip": "#6b2744", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#ffd6e3"},
    "spring":       {"bg": "#10302a", "bg2": "#173f36", "text": "#f3fbf5", "muted": "#cfe6d8", "accent": "#c4ecb0", "chip": "#2f5a48", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#f6d6ea"},
    "stpatricks":   {"bg": "#082a16", "bg2": "#0d3a1f", "text": "#f2fbf3", "muted": "#cfe8d3", "accent": "#a8e89a", "chip": "#1f5533", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#bdf0a8"},
    "easter":       {"bg": "#221a3e", "bg2": "#2d2352", "text": "#fbf8ff", "muted": "#dcd3f0", "accent": "#f5dc95", "chip": "#463a78", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#efe3ff"},
    "summer":       {"bg": "#07293b", "bg2": "#0b3a50", "text": "#f3fbff", "muted": "#cbe3ee", "accent": "#ffd98a", "chip": "#1d5470", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#ffe6a8"},
    "july4":        {"bg": "#0a1736", "bg2": "#0f2149", "text": "#ffffff", "muted": "#d3dcf0", "accent": "#ffb3b3", "chip": "#6d2230", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#ffffff"},
    "fall":         {"bg": "#2a170d", "bg2": "#3a2113", "text": "#fff5e8", "muted": "#ecd6bf", "accent": "#f6bf72", "chip": "#6a3a1c", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#f3b25a"},
    "halloween":    {"bg": "#120c17", "bg2": "#1d1324", "text": "#fff6ea", "muted": "#e3d3c2", "accent": "#ffab52", "chip": "#4a2a12", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#ff9d3d"},
    "thanksgiving": {"bg": "#26170c", "bg2": "#352010", "text": "#fff6e8", "muted": "#ecd8bf", "accent": "#f0c27a", "chip": "#66401c", "up": "#a6e6c8", "down": "#f8b6ba", "decor": "#e8a24c"},
}

# id -> label, kind, display font (large clock only), decoration style
THEMES: dict[str, dict[str, str]] = {
    "winter": {"label": "Winter", "kind": "season", "display_font": "Cinzel", "decor": "snow"},
    "christmas": {"label": "Christmas", "kind": "holiday", "display_font": "Mountains of Christmas", "decor": "lights"},
    "valentines": {"label": "Valentine's", "kind": "holiday", "display_font": "Satisfy", "decor": "hearts"},
    "spring": {"label": "Spring", "kind": "season", "display_font": "Satisfy", "decor": "blossoms"},
    "stpatricks": {"label": "St. Patrick's", "kind": "holiday", "display_font": "Cinzel", "decor": "clovers"},
    "easter": {"label": "Easter", "kind": "holiday", "display_font": "Satisfy", "decor": "eggs"},
    "summer": {"label": "Summer", "kind": "season", "display_font": "Bungee", "decor": "sun"},
    "july4": {"label": "4th of July", "kind": "holiday", "display_font": "Bungee", "decor": "fireworks"},
    "fall": {"label": "Fall", "kind": "season", "display_font": "Cinzel", "decor": "leaves"},
    "halloween": {"label": "Halloween", "kind": "holiday", "display_font": "Cinzel", "decor": "bats"},
    "thanksgiving": {"label": "Thanksgiving", "kind": "holiday", "display_font": "Cinzel", "decor": "leaves"},
}


def palette(theme: str) -> dict[str, str]:
    return dict(_PALETTES.get(theme) or _PALETTES["default"])


def palettes() -> dict[str, dict[str, str]]:
    return {k: dict(v) for k, v in _PALETTES.items()}

DEFAULT_HOLIDAY_ORDER = ["christmas", "halloween", "thanksgiving", "july4", "valentines", "stpatricks", "easter"]

DEFAULT_RANGES: dict[str, dict[str, Any]] = {
    "christmas": {"start": "12-01", "end": "12-26"},
    "halloween": {"start": "10-01", "end": "10-31"},
    "thanksgiving": {"before": 3, "after": 3},   # Monday of Thanksgiving week .. Sunday
    "july4": {"start": "07-01", "end": "07-07"},
    "valentines": {"start": "02-01", "end": "02-14"},
    "stpatricks": {"start": "03-10", "end": "03-17"},
    "easter": {"before": 7, "after": 1},          # Palm Sunday .. Easter Monday
    "spring": {"start": "03-01", "end": "05-31"},
    "summer": {"start": "06-01", "end": "08-31"},
    "fall": {"start": "09-01", "end": "11-30"},
    "winter": {"start": "12-01", "end": "02-29"},   # 02-29 so leap day is covered
}

MD_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")


def default_seasonal_config() -> dict[str, Any]:
    return {
        "mode": "auto",
        "font": "theme",
        "decorations": True,
        "animations": True,
        "holiday_order": list(DEFAULT_HOLIDAY_ORDER),
        "ranges": copy.deepcopy(DEFAULT_RANGES),
    }


def easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday (Anonymous Gregorian / Meeus algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def thanksgiving_day(year: int) -> date:
    """Fourth Thursday of November."""
    nov1 = date(year, 11, 1)
    first_thu = nov1 + timedelta(days=(3 - nov1.weekday()) % 7)
    return first_thu + timedelta(days=21)


def _md(value: Any) -> tuple[int, int] | None:
    m = MD_RE.match(str(value or "").strip())
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        return None
    try:
        date(2024, month, day)  # 2024 is a leap year so 02-29 is allowed
    except ValueError:
        return None
    return month, day


def _in_md_window(day: date, start: Any, end: Any) -> bool:
    s, e = _md(start), _md(end)
    if s is None or e is None:
        return False

    def ordinal(md: tuple[int, int]) -> int:
        # map to a day-of-year in a leap year
        return date(2024, md[0], md[1]).timetuple().tm_yday

    cur = date(2024, day.month, min(day.day, 29) if day.month == 2 else day.day).timetuple().tm_yday
    a, b = ordinal(s), ordinal(e)
    if a <= b:
        return a <= cur <= b
    return cur >= a or cur <= b  # wraps around New Year


def _computed_holiday(theme: str, year: int) -> date:
    return thanksgiving_day(year) if theme == "thanksgiving" else easter_sunday(year)


def _in_offset_window(day: date, theme: str, before: Any, after: Any) -> bool:
    try:
        before_i, after_i = int(before), int(after)
    except (TypeError, ValueError):
        return False
    before_i = max(0, min(before_i, 60))
    after_i = max(0, min(after_i, 60))
    for year in (day.year - 1, day.year, day.year + 1):
        anchor = _computed_holiday(theme, year)
        if anchor - timedelta(days=before_i) <= day <= anchor + timedelta(days=after_i):
            return True
    return False


def seasonal_settings(layout: dict[str, Any] | None) -> dict[str, Any]:
    """Merge the user's seasonal settings over the defaults, ignoring junk."""
    base = default_seasonal_config()
    raw = (layout or {}).get("seasonal") if isinstance(layout, dict) else None
    if not isinstance(raw, dict):
        return base
    mode = str(raw.get("mode") or "auto").strip().lower()
    base["mode"] = mode if mode in MODES or mode in THEMES else "auto"
    font = str(raw.get("font") or "theme").strip().lower()
    base["font"] = font if font in ("theme", "default") else "theme"
    for key in ("decorations", "animations"):
        if key in raw:
            base[key] = raw[key] is not False
    order = raw.get("holiday_order")
    if isinstance(order, list):
        cleaned = [str(x).strip().lower() for x in order if str(x).strip().lower() in DEFAULT_HOLIDAY_ORDER]
        for h in DEFAULT_HOLIDAY_ORDER:
            if h not in cleaned:
                cleaned.append(h)
        base["holiday_order"] = cleaned
    ranges = raw.get("ranges")
    if isinstance(ranges, dict):
        for theme, spec in ranges.items():
            if theme not in THEMES or not isinstance(spec, dict):
                continue
            target = base["ranges"].setdefault(theme, {})
            if theme in ("thanksgiving", "easter"):
                for k in ("before", "after"):
                    if k in spec:
                        try:
                            target[k] = max(0, min(int(spec[k]), 60))
                        except (TypeError, ValueError):
                            pass
            else:
                for k in ("start", "end"):
                    if k in spec and _md(spec[k]) is not None:
                        m, d = _md(spec[k])  # type: ignore[misc]
                        target[k] = f"{m:02d}-{d:02d}"
    return base


def theme_matches(theme: str, day: date, ranges: dict[str, Any]) -> bool:
    spec = ranges.get(theme) or DEFAULT_RANGES.get(theme) or {}
    if theme in ("thanksgiving", "easter"):
        return _in_offset_window(day, theme, spec.get("before", 0), spec.get("after", 0))
    return _in_md_window(day, spec.get("start"), spec.get("end"))


def resolve_theme(settings: dict[str, Any], day: date) -> str:
    """Return the theme id to show, or ``"default"`` for the plain look."""
    mode = settings.get("mode", "auto")
    if mode == "off":
        return "default"
    if mode in THEMES:
        return mode
    ranges = settings.get("ranges") or DEFAULT_RANGES
    for theme in settings.get("holiday_order") or DEFAULT_HOLIDAY_ORDER:
        if theme_matches(theme, day, ranges):
            return theme
    for season in ("spring", "summer", "fall", "winter"):
        if theme_matches(season, day, ranges):
            return season
    return "default"


def local_today(tz_name: str, now: datetime | None = None) -> date:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = None
    current = now or datetime.now(tz) if tz else (now or datetime.now())
    if tz and current.tzinfo is not None:
        current = current.astimezone(tz)
    return current.date()


def public_state(layout: dict[str, Any] | None, tz_name: str, now: datetime | None = None) -> dict[str, Any]:
    settings = seasonal_settings(layout)
    today = local_today(tz_name, now)
    active = resolve_theme(settings, today)
    meta = THEMES.get(active) or {}
    return {
        "mode": settings["mode"],
        "active": active,
        "label": meta.get("label", "Default"),
        "font": settings["font"],
        "display_font": meta.get("display_font", "") if active != "default" else "",
        "decor": meta.get("decor", "") if active != "default" else "",
        "decorations": settings["decorations"],
        "animations": settings["animations"],
        "today": today.isoformat(),
        "palette": palette(active),
        "themes": theme_catalog(settings["ranges"]),
        "holiday_order": list(settings["holiday_order"]),
    }


def theme_catalog(ranges: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    out = []
    ranges = ranges or DEFAULT_RANGES
    for tid, meta in THEMES.items():
        out.append({
            "id": tid,
            "label": meta["label"],
            "kind": meta["kind"],
            "display_font": meta["display_font"],
            "decor": meta["decor"],
            "palette": palette(tid),
            "range": dict(ranges.get(tid) or DEFAULT_RANGES.get(tid) or {}),
        })
    return out
