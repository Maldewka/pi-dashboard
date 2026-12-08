"""Fetch photo URLs from a public Google Photos shared album link.

The official Photos Library API stopped allowing apps to read a user's
personal library in March 2025. This module uses only *shared album links*
(photos.app.goo.gl / photos.google.com/share/...), which anyone with the
link can open, the same approach DAKboard uses for Google Photos.

Standard library only.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

GOOGLEUSER = re.compile(
    'https://lh[0-9]\\.googleusercontent\\.com/[^\\s<>\'\"]+',
    re.IGNORECASE,
)
SHARED_URL = re.compile(
    r"^https?://(?:photos\.app\.goo\.gl/[A-Za-z0-9_-]+|photos\.google\.com/(?:share|album)/[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def is_shared_album_url(url: str) -> bool:
    url = (url or "").strip()
    return bool(SHARED_URL.match(url))


def validate_album_url(url: str) -> str:
    url = (url or "").strip()
    if not is_shared_album_url(url):
        raise ValueError(
            "Expected a Google Photos shared album link "
            "(https://photos.app.goo.gl/... or https://photos.google.com/share/...)"
        )
    return url


def strip_size_params(url: str) -> str:
    """Remove trailing =w123-h456 / =s1024 / =w600-h315-p-k size suffixes."""
    url = url.rstrip("\\").rstrip()
    # Size params always start with '=' after the image id, never in the path itself
    # except older URLs have no '='. Don't strip query strings from non-lh URLs.
    if "googleusercontent.com" not in url:
        return url
    if "=" in url.rsplit("/", 1)[-1]:
        return url.rsplit("=", 1)[0]
    return url


def with_size(url: str, size: str = "w1920-h1080") -> str:
    size = (size or "w1920-h1080").lstrip("=")
    return strip_size_params(url) + "=" + size


def _extract_json_array(source: str, start: int) -> tuple[Any, int] | None:
    """Parse a JSON array starting at source[start], which must be '['."""
    if start >= len(source) or source[start] != "[":
        return None
    try:
        obj, end = json.JSONDecoder().raw_decode(source, start)
        return obj, end
    except json.JSONDecodeError:
        return None


def _extract_callback_data(html: str) -> list[Any]:
    """Return data arrays from AF_initDataCallback blocks, longest first."""
    arrays: list[list[Any]] = []
    for match in re.finditer(r"AF_initDataCallback\(", html):
        region = html[match.end() : match.end() + 8_000_000]
        idx = region.find("data:")
        if idx < 0:
            idx = region.find("data :")
        if idx < 0:
            continue
        bracket = region.find("[", idx)
        if bracket < 0 or bracket > idx + 20:
            continue
        parsed = _extract_json_array(region, bracket)
        if parsed and isinstance(parsed[0], list):
            arrays.append(parsed[0])
    arrays.sort(key=len, reverse=True)
    return arrays


def _is_photo_url(url: str) -> bool:
    if not isinstance(url, str) or "googleusercontent.com" not in url:
        return False
    path = urllib.parse.urlparse(url).path
    # Profile avatars and empty placeholders
    if path.startswith("/a/") or path.startswith("/ogw/") or "/AAAAAAAAAAI/" in path:
        return False
    return True


def _walk_photos(node: Any, found: list[dict[str, Any]], seen: set[str]) -> None:
    """Collect [url, width, height] photo records from nested lists."""
    if isinstance(node, list):
        if (
            len(node) >= 3
            and isinstance(node[0], str)
            and _is_photo_url(node[0])
            and isinstance(node[1], (int, float))
            and isinstance(node[2], (int, float))
            and node[1] > 32
            and node[2] > 32
        ):
            base = strip_size_params(node[0])
            if base not in seen:
                seen.add(base)
                found.append(
                    {
                        "url": base,
                        "width": int(node[1]),
                        "height": int(node[2]),
                    }
                )
        for item in node:
            _walk_photos(item, found, seen)


def _photos_from_phase3(data: list[Any]) -> list[dict[str, Any]]:
    """The documented shape: data[1] is a list of [uid, [url, w, h, ...], updated, ..., added]."""
    photos: list[dict[str, Any]] = []
    if len(data) < 2 or not isinstance(data[1], list):
        return photos
    for entry in data[1]:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        uid = entry[0] if isinstance(entry[0], str) else ""
        detail = entry[1]
        if not isinstance(detail, list) or len(detail) < 3 or not isinstance(detail[0], str):
            continue
        if not _is_photo_url(detail[0]):
            continue
        rec: dict[str, Any] = {
            "uid": uid,
            "url": strip_size_params(detail[0]),
            "width": int(detail[1]) if isinstance(detail[1], (int, float)) else None,
            "height": int(detail[2]) if isinstance(detail[2], (int, float)) else None,
        }
        if len(entry) > 2 and isinstance(entry[2], (int, float)):
            rec["image_update"] = int(entry[2])
        if len(entry) > 5 and isinstance(entry[5], (int, float)):
            rec["album_add"] = int(entry[5])
        photos.append(rec)
    return photos


def _album_title(data: list[Any], html: str) -> str:
    if len(data) > 3 and isinstance(data[3], list) and len(data[3]) > 1 and isinstance(data[3][1], str):
        title = data[3][1].strip()
        if title:
            return title
    match = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
    if match:
        title = re.sub(r"\s+", " ", match.group(1)).strip()
        title = re.sub(r"\s*[-|]\s*Google Photos\s*$", "", title, flags=re.I)
        if title:
            return title
    return "Google Photos album"


def parse_shared_album_html(html: str) -> dict[str, Any]:
    """Extract photos and album metadata from a shared-album HTML page."""
    arrays = _extract_callback_data(html)
    photos: list[dict[str, Any]] = []
    title = _album_title(arrays[0] if arrays else [], html)
    seen: set[str] = set()
    for data in arrays:
        for rec in _photos_from_phase3(data):
            if rec["url"] not in seen:
                seen.add(rec["url"])
                photos.append(rec)
        if not photos:
            walked: list[dict[str, Any]] = []
            _walk_photos(data, walked, seen)
            photos.extend(walked)
        maybe = _album_title(data, html)
        if maybe and maybe != "Google Photos album":
            title = maybe
    # Regex fallback only when the structured payload had no photos
    # (older page shapes, or a share page that no longer embeds ds:1).
    if not photos:
        decoded = html.replace("\\u003d", "=").replace("\\u0026", "&")
        for raw_url in GOOGLEUSER.findall(decoded):
            if not _is_photo_url(raw_url):
                continue
            # Real album photos use /pw/ (or a long legacy path); skip short thumbs
            path = raw_url.split("googleusercontent.com", 1)[-1]
            if "/pw/" not in path and len(path) < 80:
                continue
            base = strip_size_params(raw_url)
            if base not in seen:
                seen.add(base)
                photos.append({"url": base, "width": None, "height": None})
    return {"title": title, "photos": photos, "count": len(photos)}


def parse_batchexecute_photos(text: str) -> list[dict[str, Any]]:
    """Parse a PhotosUi batchexecute response for the same photo records."""
    text = text.lstrip()
    if text.startswith(")]}'"):
        text = text[4:].lstrip()
    photos: list[dict[str, Any]] = []
    seen: set[str] = set()
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        start = text.find("[", idx)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        idx = end
        payload = obj
        if isinstance(obj, list) and obj and isinstance(obj[0], list) and obj[0] and obj[0][0] == "wrb.fr":
            inner = obj[0][2] if len(obj[0]) > 2 else None
            if isinstance(inner, str):
                try:
                    payload = json.loads(inner)
                except json.JSONDecodeError:
                    payload = inner
        if isinstance(payload, list):
            for rec in _photos_from_phase3(payload):
                if rec["url"] not in seen:
                    seen.add(rec["url"])
                    photos.append(rec)
            if not photos:
                walked: list[dict[str, Any]] = []
                _walk_photos(payload, walked, seen)
                photos.extend(walked)
    return photos


def _default_getter(url: str, timeout: int = 25) -> bytes:
    import urllib.error
    import urllib.request

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Google Photos returned HTTP {exc.code} for this album link") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach Google Photos: {exc.reason}") from exc


def fetch_shared_album(url: str, getter=None, timeout: int = 25) -> dict[str, Any]:
    """Download a shared album page and return {title, photos, count, url}."""
    url = validate_album_url(url)
    raw = (getter or _default_getter)(url, timeout=timeout)
    if isinstance(raw, bytes):
        html = raw.decode("utf-8", "replace")
    else:
        html = str(raw)
    result = parse_shared_album_html(html)
    result["url"] = url
    if not result["photos"]:
        raise RuntimeError(
            "No photos found on this shared album page. The link must be a public "
            "Google Photos share (photos.app.goo.gl or photos.google.com/share/...), "
            "not a private library or signed-in-only album."
        )
    return result
