#!/usr/bin/env python3
"""Pi Dashboard self-updater (Python 3.10+ standard library only).

Two halves live in this file:

* Library functions the web server uses (check GitHub Releases, report
  status, queue a job, decide whether a request is same-origin).
* A command line runner, ``updater.py run``, that does the actual update.
  It is started by the ``pi-dashboard-update.service`` oneshot unit (through
  the root-owned helper), so restarting the dashboard service does not kill
  it.  The runner downloads, verifies, backs up, swaps files in, restarts,
  health-checks and rolls back automatically on failure.

User data is never overwritten: see ``preserve_names``.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_REPO = "Maldewka/pi-dashboard"
GITHUB_API = "https://api.github.com"
HELPER_PATH = "/usr/local/sbin/pi-dashboard-update-helper"
GREENLINE_INSTALLED = "/usr/local/sbin/greenline-trigger"
USER_AGENT = "PiDashboard-Updater/1"
ALLOWED_HOST_SUFFIXES = ("github.com", "githubusercontent.com")

# Top-level names inside the install directory that an update never touches.
ALWAYS_PRESERVE = ("config.json", "config.json.bak", "cache", "photos", "calendars", ".git", ".snapshots")
SKIP_NAMES = {"__pycache__"}
REQUIRED_FILES = ("server.py", "static/index.html", "static/settings.html")

MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 250 * 1024 * 1024
MAX_ENTRIES = 5000
MAX_NOTES_CHARS = 6000
HEALTH_TIMEOUT_SECONDS = 30
CHECK_MAX_AGE_SECONDS = 24 * 3600
ACTIVE_STATES = {"queued", "downloading", "verifying", "backing_up", "installing", "restarting", "health_check", "rolling_back"}
STALE_ACTIVE_SECONDS = 600
STEPS = ("downloading", "verifying", "backing_up", "installing", "restarting", "health_check")

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
SERVER_VERSION_RE = re.compile(r"""^VERSION\s*=\s*["']([^"']+)["']""", re.M)


class UpdateError(Exception):
    """A problem the user should be told about in plain language."""


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------

def parse_version(text: str) -> tuple | None:
    match = VERSION_RE.match((text or "").strip())
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    return (int(major), int(minor), int(patch), pre)


def _version_key(parsed: tuple) -> tuple:
    major, minor, patch, pre = parsed
    if pre is None:
        return (major, minor, patch, 1, ())
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))
    return (major, minor, patch, 0, parts)


def compare_versions(a: str, b: str) -> int:
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        raise ValueError(f"cannot compare versions {a!r} and {b!r}")
    ka, kb = _version_key(pa), _version_key(pb)
    return (ka > kb) - (ka < kb)


def is_newer(candidate: str, current: str) -> bool:
    try:
        return compare_versions(candidate, current) > 0
    except ValueError:
        return False


def read_version(server_py: Path) -> str | None:
    try:
        text = server_py.read_text(encoding="utf-8")
    except OSError:
        return None
    match = SERVER_VERSION_RE.search(text)
    return match.group(1) if match else None


# --------------------------------------------------------------------------
# Config, paths, state files
# --------------------------------------------------------------------------

def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    block = (config or {}).get("update") if isinstance(config, Mapping) else None
    block = block if isinstance(block, dict) else {}
    repo = str(block.get("repo") or DEFAULT_REPO).strip()
    if not REPO_RE.match(repo):
        repo = DEFAULT_REPO
    preserve = block.get("preserve")
    return {
        "repo": repo,
        "check_daily": block.get("check_daily", True) is not False,
        "preserve": [str(p) for p in preserve] if isinstance(preserve, list) else [],
        "state_dir": str(block.get("state_dir") or ""),
    }


def state_dir_for(config: Mapping[str, Any] | None, app_dir: Path) -> Path:
    raw = update_settings(config)["state_dir"]
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (app_dir / path)
    return app_dir.parent / f".{app_dir.name}-update"


def prev_dir_for(app_dir: Path) -> Path:
    return app_dir.parent / f"{app_dir.name}.prev"


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class StatusFile:
    """Progress/result of the current or last update job (status.json)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> dict[str, Any]:
        return load_json(self.path)

    def update(self, **fields: Any) -> dict[str, Any]:
        data = self.read()
        message = fields.get("message")
        data.update(fields)
        data["updated_at"] = time.time()
        if message:
            lines = data.get("log") if isinstance(data.get("log"), list) else []
            lines.append(f"{time.strftime('%H:%M:%S')} {message}")
            data["log"] = lines[-40:]
        state = fields.get("state")
        if state in STEPS:
            data["percent"] = int(100 * STEPS.index(state) / len(STEPS))
        write_json_atomic(self.path, data)
        return data


def is_active(status: Mapping[str, Any], now: float | None = None) -> bool:
    if status.get("state") not in ACTIVE_STATES:
        return False
    age = (now if now is not None else time.time()) - float(status.get("updated_at") or 0)
    return age < STALE_ACTIVE_SECONDS


# --------------------------------------------------------------------------
# Same-origin check for the update endpoints
# --------------------------------------------------------------------------

def request_is_same_origin(headers: Mapping[str, str | None]) -> bool:
    """CSRF guard for state-changing update requests.

    The settings page always sends ``X-Requested-With: PiDashboard``; a
    cross-site page cannot add that header without a CORS preflight, which the
    server never grants.  If a browser also sent Origin or Referer, it must
    match the Host the request was made to.
    """
    lowered = {k.lower(): (v or "") for k, v in headers.items()}
    if lowered.get("x-requested-with") != "PiDashboard":
        return False
    host = lowered.get("host", "").strip().lower()
    if not host:
        return False
    origin = lowered.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            return False
        return urllib.parse.urlparse(origin).netloc.lower() == host
    referer = lowered.get("referer", "").strip()
    if referer:
        return urllib.parse.urlparse(referer).netloc.lower() == host
    site = lowered.get("sec-fetch-site", "").strip().lower()
    if site and site not in {"same-origin", "none"}:
        return False
    return True


# --------------------------------------------------------------------------
# GitHub Releases
# --------------------------------------------------------------------------

def check_download_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_HOST_SUFFIXES
    ):
        raise UpdateError("refusing to download from a non-GitHub address")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        check_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_urlopen(req: urllib.request.Request, timeout: float = 20):  # type: ignore[no-untyped-def]
    return urllib.request.build_opener(_SafeRedirect).open(req, timeout=timeout)


def _request(url: str, accept: str) -> urllib.request.Request:
    check_download_url(url)
    return urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


def pick_asset(release: Mapping[str, Any]) -> dict[str, Any]:
    """Prefer an attached .zip asset; fall back to the tag's zipball."""
    assets = [a for a in (release.get("assets") or []) if isinstance(a, dict)]
    zips = [a for a in assets if str(a.get("name") or "").lower().endswith(".zip") and a.get("browser_download_url")]
    zips.sort(key=lambda a: (not str(a.get("name")).lower().startswith("pi-dashboard"), str(a.get("name"))))
    if zips:
        chosen = zips[0]
        digest = str(chosen.get("digest") or "")
        sha = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else None
        return {
            "kind": "asset",
            "name": str(chosen.get("name")),
            "url": str(chosen["browser_download_url"]),
            "size": int(chosen.get("size") or 0),
            "sha256": sha,
        }
    zipball = release.get("zipball_url")
    if zipball:
        return {"kind": "zipball", "name": f"{release.get('tag_name')}.zip", "url": str(zipball), "size": 0, "sha256": None}
    raise UpdateError("the latest release has no downloadable zip")


def fetch_latest_release(repo: str, urlopen: Callable[..., Any] | None = None) -> dict[str, Any]:
    if not REPO_RE.match(repo or ""):
        raise UpdateError(f"invalid update repo {repo!r}")
    opener = urlopen or default_urlopen
    url = f"{GITHUB_API}/repos/{repo}/releases/latest"
    try:
        with opener(_request(url, "application/vnd.github+json"), timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(f"no releases found for {repo}") from None
        if exc.code in (403, 429):
            raise UpdateError("GitHub rate limit reached; try again later") from None
        raise UpdateError(f"GitHub returned HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError(f"could not reach GitHub: {exc}") from None
    if not isinstance(payload, dict):
        raise UpdateError("unexpected response from GitHub")
    tag = str(payload.get("tag_name") or "")
    if parse_version(tag) is None:
        raise UpdateError(f"latest release tag {tag!r} is not a version number")
    return {
        "tag": tag,
        "version": tag.lstrip("v"),
        "name": str(payload.get("name") or tag),
        "notes": str(payload.get("body") or "")[:MAX_NOTES_CHARS],
        "html_url": str(payload.get("html_url") or ""),
        "published_at": str(payload.get("published_at") or ""),
        "asset": pick_asset(payload),
    }


def check_for_update(repo: str, current_version: str, urlopen: Callable[..., Any] | None = None) -> dict[str, Any]:
    latest = fetch_latest_release(repo, urlopen=urlopen)
    return {
        "checked_at": time.time(),
        "repo": repo,
        "current_version": current_version,
        "latest": latest,
        "update_available": is_newer(latest["version"], current_version),
    }


# --------------------------------------------------------------------------
# Preserve list
# --------------------------------------------------------------------------

def _clean_rel(raw: str) -> str | None:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text or text.startswith("/") or ".." in text.split("/"):
        return None
    return text


def _top_level_inside(app_dir: Path, raw: str) -> str | None:
    """Top-level name inside app_dir that a configured path lives under."""
    text = str(raw or "").strip()
    if not text or re.match(r"^[a-z][a-z0-9+.-]*://", text, re.I):
        return None
    path = Path(text).expanduser()
    if path.is_absolute():
        try:
            rel = path.resolve().relative_to(app_dir.resolve())
        except (ValueError, OSError):
            return None
    else:
        rel = path
    cleaned = _clean_rel(rel.as_posix())
    return cleaned.split("/")[0] if cleaned else None


def preserve_names(app_dir: Path, config: Mapping[str, Any] | None = None) -> set[str]:
    """Relative paths (files or directories) an update must never touch."""
    names = set(ALWAYS_PRESERVE)
    config = config or {}
    for raw in update_settings(config)["preserve"]:
        cleaned = _clean_rel(raw)
        if cleaned:
            names.add(cleaned)
    photos = config.get("photos") if isinstance(config.get("photos"), dict) else {}
    configured = [photos.get("folder"), photos.get("cache_folder")]
    for src in photos.get("sources") or []:
        if isinstance(src, dict):
            configured.append(src.get("folder"))
    for cal in config.get("calendars") or []:
        if isinstance(cal, dict):
            configured.append(cal.get("url"))
    for raw in configured:
        top = _top_level_inside(app_dir, str(raw or ""))
        if top:
            names.add(top)
    return names


def is_preserved(rel: str, preserve: set[str]) -> bool:
    rel = rel.strip("/")
    return any(rel == p or rel.startswith(p + "/") for p in preserve)


# --------------------------------------------------------------------------
# Download and validation
# --------------------------------------------------------------------------

def download_file(
    url: str,
    dest: Path,
    *,
    urlopen: Callable[..., Any] | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    progress: Callable[[int, int], None] | None = None,
) -> str:
    """Download to dest; return the sha256 hex digest."""
    opener = urlopen or default_urlopen
    digest = hashlib.sha256()
    total = 0
    try:
        # "*/*": api.github.com zipball URLs answer 415 to application/octet-stream.
        with opener(_request(url, "*/*"), timeout=30) as resp:
            expected = 0
            try:
                expected = int(resp.headers.get("Content-Length") or 0)
            except (AttributeError, TypeError, ValueError):
                expected = 0
            if expected > max_bytes:
                raise UpdateError("the release download is larger than the safety limit")
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise UpdateError("the release download is larger than the safety limit")
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(total, expected)
    except UpdateError:
        raise
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"download failed: HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f"download failed: {exc}") from None
    if total == 0:
        raise UpdateError("the downloaded file is empty")
    return digest.hexdigest()


def validate_zip(zip_path: Path, extract_to: Path, expected_version: str | None = None) -> Path:
    """Safely extract a release zip and confirm it is a pi-dashboard tree.

    Returns the directory that contains server.py.
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"the download is not a valid zip file ({exc})") from None
    with zf:
        infos = zf.infolist()
        if not infos or len(infos) > MAX_ENTRIES:
            raise UpdateError("the zip has an unexpected number of files")
        if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
            raise UpdateError("the zip unpacks to more than the safety limit")
        for info in infos:
            name = info.filename
            parts = name.replace("\\", "/").split("/")
            if name.startswith(("/", "\\")) or ".." in parts or re.match(r"^[A-Za-z]:", name) or "\\" in name:
                raise UpdateError(f"unsafe path in zip: {name!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise UpdateError(f"symbolic links are not allowed in a release zip: {name!r}")
        files = [i for i in infos if not i.is_dir()]
        names = [i.filename for i in files]
        if "server.py" in names:
            prefix = ""
        else:
            tops = {n.split("/", 1)[0] for n in names if "/" in n}
            candidates = [t for t in tops if f"{t}/server.py" in names]
            if len(candidates) != 1:
                raise UpdateError("the zip does not contain a pi-dashboard tree (no server.py)")
            prefix = candidates[0] + "/"
        if extract_to.exists():
            shutil.rmtree(extract_to)
        extract_to.mkdir(parents=True)
        for info in files:
            if not info.filename.startswith(prefix):
                continue
            rel = info.filename[len(prefix):]
            if not rel or any(part in SKIP_NAMES or part == ".git" for part in rel.split("/")):
                continue
            target = extract_to / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            exec_bit = (info.external_attr >> 16) & 0o111
            target.chmod(0o755 if exec_bit else 0o644)
    for required in REQUIRED_FILES:
        if not (extract_to / required).is_file():
            raise UpdateError(f"the release is missing {required}")
    server_text = (extract_to / "server.py").read_text(encoding="utf-8", errors="replace")
    if "Pi Dashboard" not in server_text[:2000]:
        raise UpdateError("server.py in the release does not look like Pi Dashboard")
    try:
        compile(server_text, "server.py", "exec")
    except (SyntaxError, ValueError) as exc:
        raise UpdateError(f"server.py in the release does not compile ({exc})") from None
    found = read_version(extract_to / "server.py")
    if not found or parse_version(found) is None:
        raise UpdateError("could not read a VERSION from the release's server.py")
    if expected_version and compare_versions(found, expected_version) != 0:
        raise UpdateError(f"release says version {found} but expected {expected_version}")
    return extract_to


# --------------------------------------------------------------------------
# File swap, backup, restore
# --------------------------------------------------------------------------

def _walk_files(root: Path) -> list[str]:
    out: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_NAMES and d != ".git"]
        for name in files:
            full = Path(current) / name
            if full.is_symlink():
                continue
            out.append(full.relative_to(root).as_posix())
    return sorted(out)


def install_tree(src_root: Path, dst_root: Path, preserve: set[str], added: list[str] | None = None) -> dict[str, list[str]]:
    """Copy src files into dst, skipping preserved paths.

    Each file is written to a temporary name in its final directory and then
    renamed, so a file is never half-written.  Files that did not exist before
    are appended to ``added`` as they are created.
    """
    result: dict[str, list[str]] = {"replaced": [], "added": added if added is not None else [], "skipped": []}
    for rel in _walk_files(src_root):
        if is_preserved(rel, preserve):
            result["skipped"].append(rel)
            continue
        dst = dst_root / rel
        existed = dst.exists()
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".updating")
        shutil.copyfile(src_root / rel, tmp)
        tmp.chmod((src_root / rel).stat().st_mode & 0o777)
        os.replace(tmp, dst)
        (result["replaced"] if existed else result["added"]).append(rel)
    return result


def make_backup(app_dir: Path, prev_dir: Path, preserve: set[str]) -> None:
    """Copy the current code to prev_dir.

    Big user-data directories (photos, cache, calendars, ...) are skipped, but
    config.json and config.json.bak are copied as a safety net.
    """
    skip = {p for p in preserve if p not in ("config.json", "config.json.bak")}
    tmp = prev_dir.with_name(prev_dir.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for rel in _walk_files(app_dir):
        if rel.endswith(".updating") or is_preserved(rel, skip):
            continue
        dst = tmp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(app_dir / rel, dst)
    if prev_dir.exists():
        shutil.rmtree(prev_dir)
    os.replace(tmp, prev_dir)


META_NAME = ".update-meta.json"


def write_meta(prev_dir: Path, **fields: Any) -> None:
    meta = load_json(prev_dir / META_NAME)
    meta.update(fields)
    write_json_atomic(prev_dir / META_NAME, meta)


def restore_backup(prev_dir: Path, app_dir: Path, preserve: set[str], added: list[str] | tuple[str, ...] = ()) -> None:
    """Put the backed-up code back and remove files the failed update added."""
    skip = set(preserve) | {META_NAME}
    install_tree(prev_dir, app_dir, skip)
    for rel in added:
        if is_preserved(rel, skip):
            continue
        try:
            (app_dir / rel).unlink()
        except OSError:
            pass


def prev_info(app_dir: Path, current_version: str) -> dict[str, Any]:
    prev = prev_dir_for(app_dir)
    version = read_version(prev / "server.py") if prev.is_dir() else None
    available = bool(version) and version != current_version
    return {"version": version, "available": available}


# --------------------------------------------------------------------------
# Privileged helper + health check
# --------------------------------------------------------------------------

def call_helper(verb: str, run: Callable[..., Any] = subprocess.run, path: str = HELPER_PATH) -> None:
    if not os.path.exists(path):
        raise UpdateError("the update helper is not installed; run ./install.sh once on the Pi")
    try:
        proc = run(["sudo", "-n", path, verb], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"helper {verb} did not run: {exc}") from None
    if proc.returncode != 0:
        detail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:200]
        raise UpdateError(f"helper {verb} failed: {detail or 'exit ' + str(proc.returncode)}")


def wait_for_health(
    port: int,
    expected_version: str,
    *,
    timeout: float = HEALTH_TIMEOUT_SECONDS,
    interval: float = 1.0,
    urlopen: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    opener = urlopen or urllib.request.urlopen
    url = f"http://127.0.0.1:{port}/api/health"
    start = monotonic()
    while True:
        try:
            with opener(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok") and str(data.get("version")) == expected_version:
                return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if monotonic() - start >= timeout:
            return False
        sleep(interval)


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------

class Context:
    def __init__(
        self,
        app_dir: Path,
        *,
        state_dir: Path | None = None,
        prev_dir: Path | None = None,
        config_path: Path | None = None,
        urlopen: Callable[..., Any] | None = None,
        helper: Callable[[str], None] | None = None,
        health_urlopen: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        health_timeout: float = HEALTH_TIMEOUT_SECONDS,
        log: Callable[[str], None] | None = None,
        installed_helper: Path | None = Path(HELPER_PATH),
    ) -> None:
        self.app_dir = Path(app_dir)
        self.config_path = Path(config_path) if config_path else self.app_dir / "config.json"
        self.state_dir = Path(state_dir) if state_dir else state_dir_for(load_json(self.config_path), self.app_dir)
        self.prev_dir = Path(prev_dir) if prev_dir else prev_dir_for(self.app_dir)
        self.urlopen = urlopen
        self.helper = helper or call_helper
        self.health_urlopen = health_urlopen
        self.sleep = sleep
        self.monotonic = monotonic
        self.health_timeout = health_timeout
        self.log = log or (lambda msg: print(msg, flush=True))
        self.installed_helper = installed_helper
        self.status = StatusFile(self.state_dir / "status.json")

    def config(self) -> dict[str, Any]:
        return load_json(self.config_path)

    def port(self) -> int:
        try:
            return int(self.config().get("port") or 8080)
        except (TypeError, ValueError):
            return 8080

    def say(self, **fields: Any) -> None:
        if fields.get("message"):
            self.log(str(fields["message"]))
        self.status.update(**fields)

    def healthy(self, version: str) -> bool:
        return wait_for_health(
            self.port(),
            version,
            timeout=self.health_timeout,
            urlopen=self.health_urlopen,
            sleep=self.sleep,
            monotonic=self.monotonic,
        )


def _restart_and_check(ctx: Context, version: str) -> bool:
    ctx.helper("refresh-units")
    ctx.helper("restart")
    return ctx.healthy(version)


def run_install(ctx: Context, job: Mapping[str, Any]) -> bool:
    current = read_version(ctx.app_dir / "server.py") or "0.0.0"
    to_version = str(job.get("version") or "")
    asset = job.get("asset") if isinstance(job.get("asset"), dict) else {}
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    ctx.status.update(
        state="downloading", action="install", from_version=current, to_version=to_version,
        started_at=time.time(), finished_at=None, error=None, notices=[], percent=0, log=[],
    )
    tmp = Path(tempfile.mkdtemp(prefix="work-", dir=ctx.state_dir))
    added: list[str] = []
    preserve = preserve_names(ctx.app_dir, ctx.config())
    installed = False
    try:
        try:
            if not is_newer(to_version, current):
                raise UpdateError(f"{to_version} is not newer than the installed {current}")
            ctx.say(state="downloading", message=f"Downloading {job.get('tag') or to_version}…")
            zip_path = tmp / "release.zip"

            def progress(done: int, total: int) -> None:
                if total:
                    pct = int(100 * (done / total) / len(STEPS))
                    ctx.status.update(percent=min(pct, 100 // len(STEPS)))

            digest = download_file(str(asset.get("url") or ""), zip_path, urlopen=ctx.urlopen, progress=progress)
            ctx.say(state="verifying", message="Verifying download…")
            wanted = asset.get("sha256")
            if wanted and digest.lower() != str(wanted).lower():
                raise UpdateError("the download does not match GitHub's checksum")
            root = validate_zip(zip_path, tmp / "extract", expected_version=to_version)
            ctx.say(state="backing_up", message=f"Backing up version {current} to {ctx.prev_dir.name}…")
            make_backup(ctx.app_dir, ctx.prev_dir, preserve)
        except UpdateError as exc:
            ctx.say(state="failed", message=f"Update stopped before any change: {exc}", error=str(exc), finished_at=time.time())
            return False
        except Exception as exc:  # noqa: BLE001
            ctx.say(state="failed", message=f"Update stopped before any change: {exc}", error=str(exc), finished_at=time.time())
            return False

        try:
            ctx.say(state="installing", message="Installing new files (config, photos and calendars are kept)…")
            write_meta(ctx.prev_dir, from_version=current, to_version=to_version, added=added)
            installed = True
            install_tree(root, ctx.app_dir, preserve, added)
            write_meta(ctx.prev_dir, added=added)
            ctx.say(state="restarting", message="Restarting the dashboard…")
            ctx.helper("refresh-units")
            ctx.helper("restart")
            ctx.say(state="health_check", message="Waiting for the new version to answer…")
            if not ctx.healthy(to_version):
                raise UpdateError(f"the new version did not pass the health check within {int(ctx.health_timeout)} seconds")
        except Exception as exc:  # noqa: BLE001
            reason = str(exc)
            write_meta(ctx.prev_dir, added=added)
            _rollback_after_failure(ctx, preserve, added, current, to_version, reason)
            return False

        notices = _helper_notices(ctx)
        ctx.say(
            state="done",
            message=f"Updated from {current} to {to_version}.",
            percent=100,
            finished_at=time.time(),
            notices=notices,
        )
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _differs(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() != b.read_bytes()
    except OSError:
        return False


def chromium_installed(which: Callable[[str], str | None] = shutil.which) -> bool:
    return any(which(name) for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"))


def install_notices(
    app_dir: Path,
    *,
    installed_helper: Path | None = Path(HELPER_PATH),
    installed_greenline: Path | None = Path(GREENLINE_INSTALLED),
    chromium: Callable[[], bool] = chromium_installed,
) -> list[str]:
    """Things a one-click update cannot do itself (it cannot run the installer
    or apt), so the user is told exactly what to run, if anything."""
    notices: list[str] = []
    rerun: list[str] = []
    new_helper = app_dir / "bin" / "pi-dashboard-update-helper"
    if installed_helper and new_helper.is_file() and installed_helper.exists() and _differs(installed_helper, new_helper):
        rerun.append("the privileged update helper")
    new_green = app_dir / "bin" / "greenline-trigger"
    if (
        installed_greenline
        and new_green.is_file()
        and installed_greenline.exists()
        and _differs(installed_greenline, new_green)
    ):
        rerun.append("the market-open trigger script that runs as root")
    if rerun:
        notices.append(
            "This release also changes " + " and ".join(rerun) + ". Run ./install.sh --no-kiosk once on the Pi "
            "to install it (the dashboard update itself is already applied)."
        )
    try:
        if not chromium():
            notices.append(
                "Chromium is not installed, so the full-screen kiosk cannot open. "
                "Run: sudo apt install -y chromium   (then reboot)."
            )
    except Exception:  # noqa: BLE001
        pass
    return notices


def _helper_notices(ctx: Context) -> list[str]:
    return install_notices(ctx.app_dir, installed_helper=ctx.installed_helper)


def _rollback_after_failure(
    ctx: Context, preserve: set[str], added: list[str], old_version: str, new_version: str, reason: str
) -> None:
    ctx.say(state="rolling_back", message=f"Update to {new_version} failed ({reason}). Rolling back to {old_version}…")
    try:
        restore_backup(ctx.prev_dir, ctx.app_dir, preserve, added)
    except Exception as exc:  # noqa: BLE001
        ctx.say(
            state="failed",
            message=f"Rollback could not restore files: {exc}. A copy of the old version is in {ctx.prev_dir}.",
            error=reason,
            finished_at=time.time(),
        )
        return
    try:
        ok = _restart_and_check(ctx, old_version)
    except Exception as exc:  # noqa: BLE001
        ctx.say(
            state="failed",
            message=f"Old files restored, but restarting failed: {exc}. Try: sudo systemctl restart pi-dashboard",
            error=reason,
            finished_at=time.time(),
        )
        return
    if ok:
        ctx.say(
            state="rolled_back",
            message=f"Update to {new_version} failed ({reason}); rolled back to {old_version}.",
            error=reason,
            finished_at=time.time(),
            percent=100,
        )
    else:
        ctx.say(
            state="failed",
            message=f"Old files restored, but version {old_version} did not answer the health check. "
            "Try: sudo systemctl restart pi-dashboard",
            error=reason,
            finished_at=time.time(),
        )


def run_rollback(ctx: Context) -> bool:
    current = read_version(ctx.app_dir / "server.py") or "0.0.0"
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    prev_version = read_version(ctx.prev_dir / "server.py") if ctx.prev_dir.is_dir() else None
    ctx.status.update(
        state="rolling_back", action="rollback", from_version=current, to_version=prev_version,
        started_at=time.time(), finished_at=None, error=None, notices=[], percent=0, log=[],
    )
    if not prev_version or prev_version == current:
        ctx.say(state="failed", message="There is no previous version to roll back to.", error="no previous version", finished_at=time.time())
        return False
    meta = load_json(ctx.prev_dir / META_NAME)
    added = [str(a) for a in meta.get("added") or []]
    preserve = preserve_names(ctx.app_dir, ctx.config())
    try:
        ctx.say(state="rolling_back", message=f"Restoring version {prev_version}…")
        restore_backup(ctx.prev_dir, ctx.app_dir, preserve, added)
        ctx.say(state="restarting", message="Restarting the dashboard…")
        ok = _restart_and_check(ctx, prev_version)
    except Exception as exc:  # noqa: BLE001
        ctx.say(state="failed", message=f"Rollback failed: {exc}", error=str(exc), finished_at=time.time())
        return False
    if not ok:
        ctx.say(state="failed", message=f"Version {prev_version} was restored but did not pass the health check.", error="health check failed", finished_at=time.time())
        return False
    ctx.say(state="done", message=f"Rolled back from {current} to {prev_version}.", percent=100, finished_at=time.time())
    return True


def run_job(ctx: Context) -> int:
    """Entry point for the oneshot unit. Always returns 0 (the result is in status.json)."""
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    lock = (ctx.state_dir / "update.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        ctx.log("another update is already running")
        return 0
    try:
        job_path = ctx.state_dir / "job.json"
        job = load_json(job_path)
        try:
            job_path.unlink()
        except OSError:
            pass
        action = job.get("action")
        if action == "install":
            run_install(ctx, job)
        elif action == "rollback":
            run_rollback(ctx)
        else:
            ctx.log("no update job queued")
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return 0


# --------------------------------------------------------------------------
# Server-facing helpers
# --------------------------------------------------------------------------

def last_check_path(state_dir: Path) -> Path:
    return state_dir / "last-check.json"


def build_status(app_dir: Path, config: Mapping[str, Any], current_version: str, helper_path: str = HELPER_PATH) -> dict[str, Any]:
    state_dir = state_dir_for(config, app_dir)
    settings = update_settings(config)
    status = StatusFile(state_dir / "status.json").read()
    last = load_json(last_check_path(state_dir))
    latest = last.get("latest") if isinstance(last.get("latest"), dict) else None
    available = bool(latest) and is_newer(str(latest.get("version")), current_version)
    prev = prev_info(app_dir, current_version)
    return {
        "version": current_version,
        "repo": settings["repo"],
        "check_daily": settings["check_daily"],
        "helper_installed": os.path.exists(helper_path),
        "running": is_active(status),
        "status": status,
        "last_check": {"checked_at": last.get("checked_at"), "latest": latest} if last else None,
        "update_available": available,
        "latest_version": latest.get("version") if latest else None,
        "rollback_available": prev["available"],
        "previous_version": prev["version"],
        "system_notices": install_notices(app_dir),
    }


def run_check(app_dir: Path, config: Mapping[str, Any], current_version: str, urlopen: Callable[..., Any] | None = None) -> dict[str, Any]:
    result = check_for_update(update_settings(config)["repo"], current_version, urlopen=urlopen)
    write_json_atomic(last_check_path(state_dir_for(config, app_dir)), result)
    return result


def queue_job(app_dir: Path, config: Mapping[str, Any], job: dict[str, Any], run: Callable[..., Any] = subprocess.run) -> None:
    """Write job.json and start the detached runner through the sudo helper."""
    state_dir = state_dir_for(config, app_dir)
    if is_active(StatusFile(state_dir / "status.json").read()):
        raise UpdateError("an update is already running")
    if not os.path.exists(HELPER_PATH):
        raise UpdateError("the update helper is not installed; run ./install.sh once on the Pi (see the README)")
    job = dict(job, requested_at=time.time())
    write_json_atomic(state_dir / "job.json", job)
    StatusFile(state_dir / "status.json").update(
        state="queued", action=job.get("action"), message="Update queued…", error=None, percent=0,
        from_version=None, to_version=job.get("version"), finished_at=None, notices=[], log=[],
    )
    try:
        call_helper("start-update", run=run)
    except UpdateError:
        try:
            (state_dir / "job.json").unlink()
        except OSError:
            pass
        StatusFile(state_dir / "status.json").update(state="failed", message="Could not start the updater.", finished_at=time.time())
        raise


def daily_check_loop(
    get_config: Callable[[], Mapping[str, Any]],
    app_dir: Path,
    current_version: str,
    *,
    first_delay: float = 300,
    poll: float = 3600,
    stop: threading.Event | None = None,
    check: Callable[..., Any] = run_check,
    log: Callable[[str], None] = lambda msg: None,
) -> None:
    """Quietly refresh last-check.json at most once a day. Never installs anything."""
    stop = stop or threading.Event()
    if stop.wait(first_delay):
        return
    while not stop.is_set():
        config = get_config()
        if update_settings(config)["check_daily"]:
            last = load_json(last_check_path(state_dir_for(config, app_dir)))
            age = time.time() - float(last.get("checked_at") or 0)
            if age >= CHECK_MAX_AGE_SECONDS:
                try:
                    check(app_dir, config, current_version)
                except Exception as exc:  # noqa: BLE001
                    log(f"daily update check failed: {exc}")
        if stop.wait(poll):
            return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pi Dashboard updater")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run", help="run the queued update job (used by the systemd unit)")
    run_p.add_argument("--app-dir", default=str(Path(__file__).resolve().parent))
    check_p = sub.add_parser("check", help="print the latest release (no changes)")
    check_p.add_argument("--app-dir", default=str(Path(__file__).resolve().parent))
    args = parser.parse_args(argv)
    app_dir = Path(args.app_dir).resolve()
    if args.cmd == "run":
        return run_job(Context(app_dir))
    config = load_json(app_dir / "config.json")
    current = read_version(app_dir / "server.py") or "0.0.0"
    try:
        result = check_for_update(update_settings(config)["repo"], current)
    except UpdateError as exc:
        print(f"check failed: {exc}")
        return 1
    print(json.dumps({k: result[k] for k in ("current_version", "update_available")} | {"latest": result["latest"]["version"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
