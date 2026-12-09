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


# ---------------------------------------------------------------------------
# Full-album paging (the same batchexecute RPC the web UI uses when scrolling)
# ---------------------------------------------------------------------------

import logging
import time

log = logging.getLogger("pi-dashboard.google_photos")

BATCHEXECUTE_URL = "https://photos.google.com/_/PhotosUi/data/batchexecute"
RPC_ID = "snAcKc"
MAX_ALBUM_PHOTOS = 20_000      # safety cap for very large family albums
PAGE_DELAY_SECONDS = 0.6       # polite pause between pages
MAX_PAGES = 400                # 20k / ~300 per page, plus slack
TOTAL_TIME_BUDGET_SECONDS = 600

_RPC_REQUEST_RE = re.compile(
    r"id:'" + RPC_ID + r"'.*?request:\[\s*\"([^\"]+)\"\s*,\s*(?:\"[^\"]*\"|null)\s*,\s*(?:\"[^\"]*\"|null)\s*,\s*\"([^\"]+)\"",
    re.S,
)


def extract_album_rpc_keys(html: str, final_url: str = "") -> tuple[str, str]:
    """Return (album_id, auth_key) used by the snAcKc paging RPC."""
    m = _RPC_REQUEST_RE.search(html or "")
    if m:
        return m.group(1), m.group(2)
    album_id = key = ""
    for candidate in (final_url,):
        if not candidate:
            continue
        parsed = urllib.parse.urlparse(candidate)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("share", "album"):
            album_id = parts[1]
        key = (urllib.parse.parse_qs(parsed.query).get("key") or [""])[0]
    if not album_id:
        m2 = re.search(r'rel="canonical"\s+href="([^"]+)"', html or "")
        if m2:
            parsed = urllib.parse.urlparse(m2.group(1))
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2:
                album_id = parts[1]
            key = key or (urllib.parse.parse_qs(parsed.query).get("key") or [""])[0]
    return album_id, key


def _ds1_payloads(text: str) -> list[list[Any]]:
    """Payload arrays from a share page (AF_initDataCallback) or a batchexecute reply."""
    stripped = text.lstrip()
    if "AF_initDataCallback(" in stripped:
        return _extract_callback_data(stripped)
    if stripped.startswith(")]}'"):
        stripped = stripped[4:].lstrip()
    out: list[list[Any]] = []
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(stripped):
        start = stripped.find("[", idx)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(stripped, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        idx = end
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, list) and item and item[0] == "wrb.fr" and len(item) > 2 and isinstance(item[2], str):
                    try:
                        inner = json.loads(item[2])
                    except json.JSONDecodeError:
                        continue
                    if isinstance(inner, list):
                        out.append(inner)
            if obj and not (isinstance(obj[0], list) and obj[0] and obj[0][0] == "wrb.fr"):
                out.append(obj)
    return out


def page_token_and_total(text: str) -> tuple[str, int | None]:
    """Next-page token (data[2]) and announced album size (data[3][21]) if present."""
    token = ""
    total: int | None = None
    for payload in _ds1_payloads(text):
        if len(payload) > 1 and isinstance(payload[1], list):
            if len(payload) > 2 and isinstance(payload[2], str) and payload[2] and not token:
                token = payload[2]
            if len(payload) > 3 and isinstance(payload[3], list) and len(payload[3]) > 21:
                val = payload[3][21]
                if isinstance(val, int) and not isinstance(val, bool) and val > 0 and total is None:
                    total = val
    return token, total


def build_batchexecute_body(album_id: str, token: str, auth_key: str) -> bytes:
    rpc_args = json.dumps([album_id, token, None, auth_key or None])
    f_req = json.dumps([[[RPC_ID, rpc_args, None, "generic"]]])
    return urllib.parse.urlencode({"f.req": f_req}).encode("utf-8")


def _default_poster(url: str, body: bytes, timeout: int = 25) -> bytes:
    import urllib.error
    import urllib.request

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Accept": "*/*",
    }
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Google Photos paging returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach Google Photos while paging: {exc.reason}") from exc


def _default_page_getter(url: str, timeout: int = 25) -> tuple[bytes, str]:
    """GET that also returns the final URL after redirects (short links)."""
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
            return response.read(), response.geturl()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Google Photos returned HTTP {exc.code} for this album link") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach Google Photos: {exc.reason}") from exc


def fetch_full_shared_album(
    url: str,
    page_getter=None,
    poster=None,
    timeout: int = 25,
    max_photos: int = MAX_ALBUM_PHOTOS,
    page_delay: float = PAGE_DELAY_SECONDS,
    max_pages: int = MAX_PAGES,
    time_budget: float = TOTAL_TIME_BUDGET_SECONDS,
    retries: int = 2,
    sleep=time.sleep,
    on_first_page=None,
) -> dict[str, Any]:
    """Load every photo of a shared album by following the paging tokens.

    Returns {title, photos, count, url, complete, pages, announced_total, warning}.
    If paging fails part-way, the photos found so far are kept and ``warning``
    explains that the rest could not be loaded.
    """
    url = validate_album_url(url)
    raw, final_url = (page_getter or _default_page_getter)(url, timeout=timeout)
    html = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    result = parse_shared_album_html(html)
    photos: list[dict[str, Any]] = list(result["photos"])
    if not photos:
        raise RuntimeError(
            "No photos found on this shared album page. The link must be a public "
            "Google Photos share (photos.app.goo.gl or photos.google.com/share/...), "
            "not a private library or signed-in-only album."
        )
    seen = {p["url"] for p in photos}
    token, announced = page_token_and_total(html)
    if on_first_page is not None and token:
        try:
            on_first_page({"title": result.get("title") or "", "photos": list(photos)})
        except Exception:  # noqa: BLE001
            pass
    album_id, auth_key = extract_album_rpc_keys(html, final_url)
    pages = 1
    complete = not token
    warning = None
    started = time.monotonic()
    seen_tokens = {token}
    poster = poster or _default_poster
    while token and not complete:
        if len(photos) >= max_photos:
            warning = f"album is larger than the {max_photos:,} photo safety cap; showing the first {len(photos):,}"
            break
        if pages >= max_pages or (time.monotonic() - started) > time_budget:
            warning = f"stopped paging after {pages} pages; showing first {len(photos):,}, could not load the rest"
            break
        if not album_id:
            warning = f"could not find the album id for paging; showing first {len(photos):,}, could not load the rest"
            break
        if page_delay > 0:
            sleep(page_delay)
        body = build_batchexecute_body(album_id, token, auth_key)
        text = ""
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = poster(f"{BATCHEXECUTE_URL}?rpcids={RPC_ID}&hl=en&rt=c", body, timeout=timeout)
                text = resp.decode("utf-8", "replace") if isinstance(resp, bytes) else str(resp)
                if RPC_ID not in text and not parse_batchexecute_photos(text):
                    raise RuntimeError("unexpected paging response")
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < retries:
                    sleep(min(8.0, 1.5 * (2 ** attempt)))
        if last_exc is not None:
            warning = f"showing first {len(photos):,}, could not load the rest ({last_exc})"
            break
        page_photos = parse_batchexecute_photos(text)
        next_token, page_total = page_token_and_total(text)
        pages += 1
        added = 0
        for rec in page_photos:
            if rec["url"] in seen:
                continue
            seen.add(rec["url"])
            photos.append(rec)
            added += 1
            if len(photos) >= max_photos:
                break
        if page_total and not announced:
            announced = page_total
        if not next_token:
            complete = True
            break
        if next_token in seen_tokens or added == 0:
            warning = f"paging stopped early (repeated page); showing first {len(photos):,}, could not load the rest"
            break
        seen_tokens.add(next_token)
        token = next_token
    if len(photos) > max_photos:
        photos = photos[:max_photos]
    if complete and announced and len(photos) < announced:
        # Google's announced count can include videos; only warn if clearly short.
        pass
    return {
        "title": result.get("title") or "",
        "photos": photos,
        "count": len(photos),
        "url": url,
        "complete": complete,
        "pages": pages,
        "announced_total": announced,
        "warning": warning,
    }
