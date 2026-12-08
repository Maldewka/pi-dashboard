"""Minimal RFC 5545 VEVENT parser: recurrences, all-day events, time zones.

Standard library only. Supports the RRULE parts commonly found in Google,
Apple, and Outlook calendars: FREQ, INTERVAL, COUNT, UNTIL, BYDAY (including
ordinals like 4TH / -1MO), BYMONTH, BYMONTHDAY, WKST, plus EXDATE and
RECURRENCE-ID overrides.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}

WINDOWS_TZ = {
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Alaskan Standard Time": "America/Anchorage",
    "Pacific Standard Time": "America/Los_Angeles",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mountain Standard Time": "America/Denver",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "Central Standard Time": "America/Chicago",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Atlantic Standard Time": "America/Halifax",
    "Newfoundland Standard Time": "America/St_Johns",
    "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "GTB Standard Time": "Europe/Bucharest",
    "FLE Standard Time": "Europe/Kyiv",
    "Israel Standard Time": "Asia/Jerusalem",
    "Russian Standard Time": "Europe/Moscow",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Arabic Standard Time": "Asia/Baghdad",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "India Standard Time": "Asia/Kolkata",
    "Pakistan Standard Time": "Asia/Karachi",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "SE Asia Standard Time": "Asia/Bangkok",
    "China Standard Time": "Asia/Shanghai",
    "Singapore Standard Time": "Asia/Singapore",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "W. Australia Standard Time": "Australia/Perth",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "Tasmania Standard Time": "Australia/Hobart",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "UTC-02": "Etc/GMT+2",
}


def resolve_tz(name: str | None, fallback: ZoneInfo) -> ZoneInfo:
    if not name:
        return fallback
    name = name.strip().strip('"').lstrip("/")
    if name.upper() in {"UTC", "GMT", "Z"}:
        return ZoneInfo("UTC")
    mapped = WINDOWS_TZ.get(name, name)
    try:
        return ZoneInfo(mapped)
    except ZoneInfoNotFoundError:
        return fallback


def unfold(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)
    return text.split("\n")


def parse_name_params_value(field: str) -> tuple[str, dict[str, str], str]:
    if ":" not in field:
        return field.upper(), {}, ""
    meta, value = field.split(":", 1)
    parts = meta.split(";")
    name = parts[0].upper()
    params: dict[str, str] = {}
    for part in parts[1:]:
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.upper()] = val.strip('"')
        elif part:
            params[part.upper()] = "TRUE"
    return name, params, value


def unescape(value: str) -> str:
    return (
        value.replace("\\\\", "\x00")
        .replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\x00", "\\")
    )


def parse_ics_datetime(
    value: str, params: dict[str, str], fallback_tz: ZoneInfo
) -> tuple[dt.date | dt.datetime, bool]:
    value = value.strip()
    is_date = params.get("VALUE", "").upper() == "DATE" or (
        "T" not in value and len(value) >= 8
    )
    if is_date:
        return dt.date(int(value[0:4]), int(value[4:6]), int(value[6:8])), True
    zulu = value.endswith("Z")
    core = value[:-1] if zulu else value
    if len(core) >= 15:
        parsed = dt.datetime.strptime(core[:15], "%Y%m%dT%H%M%S")
    elif len(core) >= 13:
        parsed = dt.datetime.strptime(core[:13], "%Y%m%dT%H%M")
    else:
        raise ValueError(f"Unrecognized DATE-TIME: {value}")
    if zulu:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    elif "TZID" in params:
        parsed = parsed.replace(tzinfo=resolve_tz(params["TZID"], fallback_tz))
    else:
        parsed = parsed.replace(tzinfo=fallback_tz)
    return parsed, False


def parse_duration(spec: str) -> dt.timedelta:
    sign = -1 if spec.startswith("-") else 1
    spec = spec.lstrip("+-")
    if not spec.startswith("P"):
        return dt.timedelta(0)
    spec = spec[1:]
    days = weeks = hours = minutes = seconds = 0
    if "T" in spec:
        date_part, time_part = spec.split("T", 1)
    else:
        date_part, time_part = spec, ""
    match = re.search(r"(\d+)W", date_part)
    if match:
        weeks = int(match.group(1))
    match = re.search(r"(\d+)D", date_part)
    if match:
        days = int(match.group(1))
    match = re.search(r"(\d+)H", time_part)
    if match:
        hours = int(match.group(1))
    match = re.search(r"(\d+)M", time_part)
    if match:
        minutes = int(match.group(1))
    match = re.search(r"(\d+)S", time_part)
    if match:
        seconds = int(match.group(1))
    return sign * dt.timedelta(
        weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds
    )


def parse_rrule(value: str) -> dict[str, Any]:
    rule: dict[str, Any] = {"INTERVAL": 1}
    for part in value.split(";"):
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        key = key.upper().strip()
        raw = raw.strip()
        if key in {"FREQ", "WKST"}:
            rule[key] = raw.upper()
        elif key in {"INTERVAL", "COUNT"}:
            rule[key] = int(raw)
        elif key == "UNTIL":
            rule[key] = raw
        elif key in {
            "BYDAY",
            "BYMONTHDAY",
            "BYMONTH",
            "BYSETPOS",
            "BYHOUR",
            "BYMINUTE",
            "BYYEARDAY",
            "BYWEEKNO",
        }:
            rule[key] = raw
    return rule


def parse_byday(value: str) -> list[tuple[int | None, int]]:
    out: list[tuple[int | None, int]] = []
    for token in value.split(","):
        token = token.strip().upper()
        match = re.match(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$", token)
        if match:
            ordinal, weekday = match.groups()
            out.append((int(ordinal) if ordinal else None, WEEKDAY_MAP[weekday]))
    return out


def parse_int_list(value: str) -> list[int]:
    return [int(part) for part in value.split(",") if part.strip()]


def nth_weekday_of_month(year: int, month: int, nth: int, weekday: int) -> dt.date | None:
    last_day = calendar.monthrange(year, month)[1]
    if nth > 0:
        first = dt.date(year, month, 1)
        day = 1 + (weekday - first.weekday()) % 7 + (nth - 1) * 7
        if day > last_day:
            return None
        return dt.date(year, month, day)
    last = dt.date(year, month, last_day)
    day = last_day - (last.weekday() - weekday) % 7 + (nth + 1) * 7
    if day < 1:
        return None
    return dt.date(year, month, day)


def _week_start(day: dt.date, wkst: int) -> dt.date:
    return day - dt.timedelta(days=(day.weekday() - wkst) % 7)


def _parse_until(raw: str, all_day: bool, fallback_tz: ZoneInfo) -> dt.date | dt.datetime:
    params = {"VALUE": "DATE"} if ("T" not in raw and not raw.endswith("Z") and len(raw) == 8) else {}
    parsed, is_date = parse_ics_datetime(raw, params, fallback_tz)
    if all_day:
        return parsed if isinstance(parsed, dt.date) and not isinstance(parsed, dt.datetime) else parsed.date()
    if isinstance(parsed, dt.datetime):
        return parsed
    return dt.datetime.combine(parsed, dt.time.max, tzinfo=fallback_tz)


def _as_local_date(value: dt.date | dt.datetime, tz: ZoneInfo) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.astimezone(tz).date()
    return value


def _combine(day: dt.date, template: dt.date | dt.datetime, all_day: bool, tz: ZoneInfo):
    if all_day or not isinstance(template, dt.datetime):
        return day
    localized = template.astimezone(tz)
    return dt.datetime.combine(day, localized.timetz())


def _until_passed(occurrence, until_value, all_day: bool, tz: ZoneInfo) -> bool:
    if until_value is None:
        return False
    if all_day:
        occ_date = occurrence if isinstance(occurrence, dt.date) and not isinstance(occurrence, dt.datetime) else _as_local_date(occurrence, tz)
        until_date = until_value if isinstance(until_value, dt.date) and not isinstance(until_value, dt.datetime) else _as_local_date(until_value, tz)
        return occ_date > until_date
    occ = occurrence if isinstance(occurrence, dt.datetime) else dt.datetime.combine(occurrence, dt.time.min, tzinfo=tz)
    until = until_value if isinstance(until_value, dt.datetime) else dt.datetime.combine(until_value, dt.time.max, tzinfo=tz)
    return occ.astimezone(dt.timezone.utc) > until.astimezone(dt.timezone.utc)


def month_candidates(year: int, month: int, rule: dict[str, Any], dtstart: dt.date) -> list[dt.date]:
    days: list[dt.date] = []
    if "BYDAY" in rule and "BYMONTHDAY" not in rule:
        for ordinal, weekday in parse_byday(rule["BYDAY"]):
            if ordinal is None:
                # Every such weekday in the month.
                d = nth_weekday_of_month(year, month, 1, weekday)
                while d is not None:
                    days.append(d)
                    nxt = d + dt.timedelta(days=7)
                    d = nxt if nxt.month == month else None
            else:
                found = nth_weekday_of_month(year, month, ordinal, weekday)
                if found:
                    days.append(found)
    elif "BYMONTHDAY" in rule:
        last = calendar.monthrange(year, month)[1]
        for raw in parse_int_list(rule["BYMONTHDAY"]):
            day_num = last + 1 + raw if raw < 0 else raw
            if 1 <= day_num <= last:
                days.append(dt.date(year, month, day_num))
        if "BYDAY" in rule:
            weekdays = {wd for _ord, wd in parse_byday(rule["BYDAY"])}
            days = [d for d in days if d.weekday() in weekdays]
    else:
        last = calendar.monthrange(year, month)[1]
        day_num = min(dtstart.day, last)
        # RFC 5545: skip invalid dates (e.g. Feb 29 in common years) rather than clamp
        # except when DTSTART is not a leap day we can use the same day of month.
        if dtstart.day <= last:
            days.append(dt.date(year, month, dtstart.day))
        elif dtstart.day == 29 and month == 2:
            pass
        else:
            days.append(dt.date(year, month, last))
    unique = sorted(set(days))
    if "BYSETPOS" in rule and unique:
        picked: list[dt.date] = []
        for pos in parse_int_list(rule["BYSETPOS"]):
            idx = pos - 1 if pos > 0 else len(unique) + pos
            if 0 <= idx < len(unique):
                picked.append(unique[idx])
        unique = sorted(set(picked))
    return unique


def expand_rrule(
    dtstart: dt.date | dt.datetime,
    all_day: bool,
    rrule_value: str,
    window_start: dt.date,
    window_end: dt.date,
    fallback_tz: ZoneInfo,
    max_occurrences: int = 10000,
) -> list[dt.date | dt.datetime]:
    rule = parse_rrule(rrule_value)
    freq = rule.get("FREQ")
    if not freq:
        return [dtstart]
    interval = max(1, int(rule.get("INTERVAL", 1)))
    count = rule.get("COUNT")
    wkst = WEEKDAY_MAP.get(rule.get("WKST", "MO"), 0)
    until = _parse_until(rule["UNTIL"], all_day, fallback_tz) if "UNTIL" in rule else None
    start_date = _as_local_date(dtstart, fallback_tz)
    occurrences: list[dt.date | dt.datetime] = []
    emitted = 0

    def consider(day: dt.date) -> bool:
        nonlocal emitted
        if day < start_date:
            return True
        occ = _combine(day, dtstart, all_day, fallback_tz)
        if _until_passed(occ, until, all_day, fallback_tz):
            return False
        emitted += 1
        if count is not None and emitted > count:
            return False
        if day <= window_end and (not isinstance(occ, dt.datetime) or occ.astimezone(fallback_tz).date() <= window_end):
            if day >= window_start or (
                isinstance(occ, dt.datetime) and occ.astimezone(fallback_tz).date() >= window_start
            ):
                occurrences.append(occ)
        return not (count is not None and emitted >= count)

    if freq == "DAILY":
        # Align to interval from dtstart.
        if start_date < window_start:
            delta = (window_start - start_date).days
            skip = (delta // interval) * interval
            # Still need COUNT from the beginning, so walk from start if COUNT is set.
            cursor = start_date if count is not None else start_date + dt.timedelta(days=skip)
        else:
            cursor = start_date
        guard = 0
        while cursor <= window_end or (count is not None and emitted < count and cursor <= start_date + dt.timedelta(days=interval * max_occurrences)):
            if not consider(cursor):
                break
            cursor += dt.timedelta(days=interval)
            guard += 1
            if guard > max_occurrences:
                break
    elif freq == "WEEKLY":
        byday = parse_byday(rule["BYDAY"]) if "BYDAY" in rule else [(None, start_date.weekday())]
        weekdays = [wd for _ord, wd in byday] or [start_date.weekday()]
        cursor = _week_start(start_date, wkst)
        # If COUNT is unset we can jump close to the window.
        if count is None and cursor < _week_start(window_start, wkst):
            weeks = (_week_start(window_start, wkst) - cursor).days // 7
            weeks = (weeks // interval) * interval
            cursor += dt.timedelta(weeks=weeks)
        guard = 0
        stop_week = _week_start(window_end, wkst)
        while cursor <= stop_week or (count is not None and emitted < count):
            for weekday in weekdays:
                day = cursor + dt.timedelta(days=(weekday - wkst) % 7)
                if not consider(day):
                    return occurrences
            cursor += dt.timedelta(weeks=interval)
            guard += 1
            if guard > max_occurrences:
                break
            if count is None and cursor > stop_week:
                break
    elif freq == "MONTHLY":
        y, m = start_date.year, start_date.month
        guard = 0
        while True:
            months_from_start = (y - start_date.year) * 12 + (m - start_date.month)
            if months_from_start >= 0 and months_from_start % interval == 0:
                for day in month_candidates(y, m, rule, start_date):
                    if not consider(day):
                        return occurrences
            if count is None and dt.date(y, m, 1) > window_end:
                break
            m += 1
            if m > 12:
                m = 1
                y += 1
            guard += 1
            if guard > max_occurrences:
                break
    elif freq == "YEARLY":
        months = parse_int_list(rule["BYMONTH"]) if "BYMONTH" in rule else [start_date.month]
        y = start_date.year
        guard = 0
        while True:
            if (y - start_date.year) % interval == 0:
                for month in months:
                    yearly_rule = dict(rule)
                    # If no BYMONTHDAY/BYDAY, month_candidates uses dtstart.day
                    for day in month_candidates(y, month, yearly_rule, start_date):
                        if not consider(day):
                            return occurrences
            if count is None and y > window_end.year:
                break
            y += 1
            guard += 1
            if guard > max_occurrences:
                break
    else:
        # Unsupported frequency: still include DTSTART if it lands in the window.
        consider(start_date)
    return occurrences


def _prop(props: dict, name: str, default=None):
    items = props.get(name)
    if not items:
        return default
    return items[0]


def _exdates(props: dict, fallback_tz: ZoneInfo) -> set[tuple]:
    stamps: set[tuple] = set()
    for params, value in props.get("EXDATE", []):
        for chunk in value.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            parsed, is_date = parse_ics_datetime(chunk, params, fallback_tz)
            if is_date:
                stamps.add(("date", parsed if isinstance(parsed, dt.date) else parsed.date()))
            else:
                assert isinstance(parsed, dt.datetime)
                stamps.add(("dt", parsed.astimezone(dt.timezone.utc).replace(microsecond=0)))
    return stamps


def _is_excluded(occ: dt.date | dt.datetime, all_day: bool, exdates: set[tuple], tz: ZoneInfo) -> bool:
    if all_day or not isinstance(occ, dt.datetime):
        day = occ if isinstance(occ, dt.date) and not isinstance(occ, dt.datetime) else _as_local_date(occ, tz)
        return ("date", day) in exdates or ("dt", None) in exdates
    utc = occ.astimezone(dt.timezone.utc).replace(microsecond=0)
    return ("dt", utc) in exdates or ("date", occ.astimezone(tz).date()) in exdates


def parse_vevents(text: str, fallback_tz: ZoneInfo) -> list[dict[str, Any]]:
    lines = unfold(text)
    events: list[dict[str, Any]] = []
    current: dict[str, list[tuple[dict[str, str], str]]] | None = None
    in_event = False
    for line in lines:
        if not line.strip():
            continue
        name, params, value = parse_name_params_value(line)
        if name == "BEGIN" and value.upper() == "VEVENT":
            current = {}
            in_event = True
            continue
        if name == "END" and value.upper() == "VEVENT":
            if current is not None:
                events.append(current)
            current = None
            in_event = False
            continue
        if in_event and current is not None and name not in {"BEGIN", "END"}:
            current.setdefault(name, []).append((params, value))
    parsed: list[dict[str, Any]] = []
    for props in events:
        status = (_prop(props, "STATUS") or ({}, ""))[1].upper()
        if status == "CANCELLED":
            continue
        start_item = _prop(props, "DTSTART")
        if not start_item:
            continue
        start_params, start_val = start_item
        try:
            start, all_day = parse_ics_datetime(start_val, start_params, fallback_tz)
        except (ValueError, IndexError):
            continue
        end = None
        end_item = _prop(props, "DTEND")
        duration_item = _prop(props, "DURATION")
        if end_item:
            try:
                end, end_all_day = parse_ics_datetime(end_item[1], end_item[0], fallback_tz)
                all_day = all_day or end_all_day
            except (ValueError, IndexError):
                end = None
        elif duration_item:
            try:
                delta = parse_duration(duration_item[1])
                if all_day and isinstance(start, dt.date) and not isinstance(start, dt.datetime):
                    end = start + delta
                elif isinstance(start, dt.datetime):
                    end = start + delta
            except (ValueError, IndexError):
                end = None
        if end is None:
            if all_day:
                end = (start if isinstance(start, dt.date) else start.date()) + dt.timedelta(days=1)
            elif isinstance(start, dt.datetime):
                end = start + dt.timedelta(hours=1)
        summary = unescape((_prop(props, "SUMMARY") or ({}, ""))[1])
        description = unescape((_prop(props, "DESCRIPTION") or ({}, ""))[1])
        location = unescape((_prop(props, "LOCATION") or ({}, ""))[1])
        uid = (_prop(props, "UID") or ({}, ""))[1]
        rrule_item = _prop(props, "RRULE")
        rec_id = _prop(props, "RECURRENCE-ID")
        recurrence_id = None
        if rec_id:
            try:
                recurrence_id, _ = parse_ics_datetime(rec_id[1], rec_id[0], fallback_tz)
            except (ValueError, IndexError):
                recurrence_id = None
        parsed.append(
            {
                "uid": uid,
                "summary": summary or "(No title)",
                "description": description,
                "location": location,
                "start": start,
                "end": end,
                "all_day": all_day,
                "rrule": rrule_item[1] if rrule_item else None,
                "exdates": _exdates(props, fallback_tz),
                "recurrence_id": recurrence_id,
                "props": props,
            }
        )
    return parsed


def _duration_of(event: dict[str, Any]) -> dt.timedelta:
    start, end = event["start"], event["end"]
    if start is None or end is None:
        return dt.timedelta(days=1) if event["all_day"] else dt.timedelta(hours=1)
    if isinstance(start, dt.datetime) and isinstance(end, dt.datetime):
        return end - start
    if isinstance(start, dt.date) and isinstance(end, dt.date):
        return end - start
    return dt.timedelta(days=1)


def _end_from(start, duration, all_day: bool):
    if all_day and isinstance(start, dt.date) and not isinstance(start, dt.datetime):
        return start + duration
    if isinstance(start, dt.datetime):
        return start + duration
    return start + duration


def expand_calendar(
    text: str,
    window_start: dt.date,
    window_end: dt.date,
    fallback_tz: ZoneInfo,
) -> list[dict[str, Any]]:
    """Return occurrence dicts with start/end in the inclusive date window."""
    events = parse_vevents(text, fallback_tz)
    by_uid: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_uid.setdefault(event["uid"] or id(event), []).append(event)

    occurrences: list[dict[str, Any]] = []
    for _uid, group in by_uid.items():
        overrides: dict[tuple, dict[str, Any]] = {}
        masters = []
        singles = []
        for event in group:
            if event["recurrence_id"] is not None:
                key = _occ_key(event["recurrence_id"], event["all_day"], fallback_tz)
                overrides[key] = event
            elif event["rrule"]:
                masters.append(event)
            else:
                singles.append(event)

        def append_occ(event: dict[str, Any], start, end) -> None:
            occurrences.append(
                {
                    "uid": event["uid"],
                    "summary": event["summary"],
                    "description": event["description"],
                    "location": event["location"],
                    "start": start,
                    "end": end,
                    "all_day": event["all_day"],
                }
            )

        for event in masters:
            duration = _duration_of(event)
            for occ_start in expand_rrule(
                event["start"],
                event["all_day"],
                event["rrule"],
                window_start,
                window_end,
                fallback_tz,
            ):
                if _is_excluded(occ_start, event["all_day"], event["exdates"], fallback_tz):
                    continue
                key = _occ_key(occ_start, event["all_day"], fallback_tz)
                if key in overrides:
                    override = overrides.pop(key)
                    append_occ(override, override["start"], override["end"])
                    continue
                append_occ(event, occ_start, _end_from(occ_start, duration, event["all_day"]))

        # Overrides whose original occurrence was outside the generated set
        for override in overrides.values():
            if _overlaps_window(override["start"], override["end"], override["all_day"], window_start, window_end, fallback_tz):
                append_occ(override, override["start"], override["end"])

        for event in singles:
            if _overlaps_window(event["start"], event["end"], event["all_day"], window_start, window_end, fallback_tz):
                append_occ(event, event["start"], event["end"])

    return occurrences


def _occ_key(value: dt.date | dt.datetime, all_day: bool, tz: ZoneInfo) -> tuple:
    if all_day or not isinstance(value, dt.datetime):
        day = value if isinstance(value, dt.date) and not isinstance(value, dt.datetime) else _as_local_date(value, tz)
        return ("date", day)
    return ("dt", value.astimezone(dt.timezone.utc).replace(microsecond=0))


def _overlaps_window(start, end, all_day: bool, window_start: dt.date, window_end: dt.date, tz: ZoneInfo) -> bool:
    if start is None:
        return False
    if all_day or not isinstance(start, dt.datetime):
        start_date = start if isinstance(start, dt.date) and not isinstance(start, dt.datetime) else _as_local_date(start, tz)
        if end is None:
            end_date = start_date + dt.timedelta(days=1)
        else:
            end_date = end if isinstance(end, dt.date) and not isinstance(end, dt.datetime) else _as_local_date(end, tz)
        # DTEND is exclusive for all-day events.
        last_inclusive = end_date - dt.timedelta(days=1) if end_date > start_date else start_date
        return start_date <= window_end and last_inclusive >= window_start
    start_date = start.astimezone(tz).date()
    end_dt = end if isinstance(end, dt.datetime) else start + dt.timedelta(hours=1)
    end_date = end_dt.astimezone(tz).date()
    if end_dt.astimezone(tz).time() == dt.time(0, 0) and end_dt > start:
        end_date = end_date - dt.timedelta(days=1)
    return start_date <= window_end and end_date >= window_start


def occurrence_to_json(occ: dict[str, Any], tz: ZoneInfo, color: str, calendar_name: str) -> dict[str, Any]:
    start, end, all_day = occ["start"], occ["end"], occ["all_day"]
    if all_day or not isinstance(start, dt.datetime):
        start_date = start if isinstance(start, dt.date) and not isinstance(start, dt.datetime) else _as_local_date(start, tz)
        if end is None:
            end_date = start_date + dt.timedelta(days=1)
        else:
            end_date = end if isinstance(end, dt.date) and not isinstance(end, dt.datetime) else _as_local_date(end, tz)
        return {
            "summary": occ["summary"],
            "description": occ.get("description") or "",
            "location": occ.get("location") or "",
            "all_day": True,
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "start_iso": None,
            "end_iso": None,
            "color": color,
            "calendar": calendar_name,
        }
    start_local = start.astimezone(tz)
    end_local = end.astimezone(tz) if isinstance(end, dt.datetime) else start_local + dt.timedelta(hours=1)
    return {
        "summary": occ["summary"],
        "description": occ.get("description") or "",
        "location": occ.get("location") or "",
        "all_day": False,
        "start": start_local.date().isoformat(),
        "end": end_local.date().isoformat(),
        "start_iso": start_local.isoformat(),
        "end_iso": end_local.isoformat(),
        "color": color,
        "calendar": calendar_name,
    }
