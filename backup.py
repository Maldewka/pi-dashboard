#!/usr/bin/env python3
"""Settings backup, restore and local snapshots for Pi Dashboard (stdlib only).

A backup is a single zip named ``pi-dashboard-backup-YYYYMMDD.zip`` holding:

* ``manifest.json``  format marker, app version, creation time, what's inside
* ``config.json``    the settings, exactly as saved on the Pi
* ``calendars/NN/…`` local ICS files that the config points at (default)
* ``photos/NN/…``    local photo folders the config points at (optional)
* ``FILES``          sha256 of every data file, to catch damaged downloads

Restore never deletes anything: files already at the destination are kept if
identical, otherwise the backup copy is written next to them under a new name
and the restored config is pointed at that copy.

Local snapshots: every time config.json is saved, the previous content is
kept under ``.snapshots/`` (the last SNAPSHOT_KEEP).  They survive software
updates because the updater never touches that folder.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

FORMAT = "pi-dashboard-backup"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
CONFIG_NAME = "config.json"
HASHES = "FILES"
SNAPSHOT_DIR_NAME = ".snapshots"
SNAPSHOT_KEEP = 10

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
CALENDAR_EXTENSIONS = {".ics", ".ical", ".ifb", ".vcs"}

MAX_BACKUP_BYTES = 1024 * 1024 * 1024  # upload / compressed size
MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ENTRIES = 20000
MAX_CONFIG_BYTES = 2 * 1024 * 1024


class BackupError(Exception):
    """A problem with a backup the user should be told about in plain language."""


_LOCK = threading.Lock()
_LAST_SNAPSHOT_HASH: dict[str, str] = {}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def is_remote(raw: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", str(raw or "").strip(), re.I))


def resolve_local(base_dir: Path, raw: str) -> Path:
    path = Path(str(raw).strip()).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_json_bytes(data: bytes, what: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BackupError(f"{what} is not valid JSON ({exc})") from None


def read_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = _load_json_bytes(path.read_bytes(), path.name)
    if not isinstance(data, dict):
        raise BackupError(f"{path.name} does not contain a settings object")
    return data


def local_references(config: dict[str, Any], config_dir: Path) -> tuple[list[dict], list[dict]]:
    """Return (calendar refs, photo-folder refs) for local files/folders in the config.

    Each ref: {"kind", "index", "key", "value" (as written), "path" (resolved)}.
    """
    calendars: list[dict] = []
    photos: list[dict] = []
    for i, cal in enumerate(config.get("calendars") or []):
        if not isinstance(cal, dict):
            continue
        url = str(cal.get("url") or "").strip()
        if url and not is_remote(url):
            calendars.append({"kind": "calendar", "index": i, "key": "url", "value": url,
                              "path": resolve_local(config_dir, url)})
    pcfg = config.get("photos") if isinstance(config.get("photos"), dict) else {}
    sources = pcfg.get("sources")
    if isinstance(sources, list) and sources:
        for i, src in enumerate(sources):
            if not isinstance(src, dict):
                continue
            typ = str(src.get("type") or "local").strip().lower()
            if typ in {"local", "folder", "dir"}:
                folder = str(src.get("folder") or pcfg.get("folder") or "photos")
                if not is_remote(folder):
                    photos.append({"kind": "photo_source", "index": i, "key": "folder", "value": folder,
                                   "path": resolve_local(config_dir, folder)})
    else:
        folder = str(pcfg.get("folder") or "photos")
        if not is_remote(folder):
            photos.append({"kind": "photo_folder", "index": None, "key": "folder", "value": folder,
                           "path": resolve_local(config_dir, folder)})
    return calendars, photos


def _set_ref(config: dict[str, Any], ref: dict, new_value: str) -> None:
    if ref["kind"] == "calendar":
        config["calendars"][ref["index"]]["url"] = new_value
    elif ref["kind"] == "photo_source":
        config["photos"]["sources"][ref["index"]]["folder"] = new_value
    else:
        config.setdefault("photos", {})["folder"] = new_value


def _get_ref(config: dict[str, Any], ref: dict) -> str | None:
    try:
        if ref["kind"] == "calendar":
            return str(config["calendars"][ref["index"]]["url"])
        if ref["kind"] == "photo_source":
            return str(config["photos"]["sources"][ref["index"]]["folder"])
        return str(config["photos"]["folder"])
    except (KeyError, IndexError, TypeError):
        return None


def _photo_files(folder: Path) -> list[Path]:
    out: list[Path] = []
    for current, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            p = Path(current) / name
            if p.suffix.lower() in PHOTO_EXTENSIONS and not name.startswith(".") and not p.is_symlink():
                out.append(p)
    return out


def _list_calendar_dir(folder: Path) -> list[Path]:
    return [p for p in sorted(folder.iterdir()) if p.is_file() and p.suffix.lower() in CALENDAR_EXTENSIONS
            and not p.name.startswith(".")]


def backup_filename(include_photos: bool = False, now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d")
    return f"pi-dashboard-backup-{stamp}{'-with-photos' if include_photos else ''}.zip"


# --------------------------------------------------------------------------
# create
# --------------------------------------------------------------------------

def build_backup(
    config_path: Path,
    app_version: str,
    *,
    include_photos: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Build a backup zip in memory. Returns (zip bytes, manifest)."""
    config_dir = config_path.parent
    config_bytes = config_path.read_bytes() if config_path.exists() else b"{}\n"
    config = read_config_file(config_path)
    calendars, photos = local_references(config, config_dir)

    entries: list[tuple[str, Path]] = []  # (archive name, source file)
    files_meta: list[dict[str, Any]] = []
    notes: list[str] = []
    seen: dict[Path, str] = {}

    def add_calendar(ref: dict) -> None:
        src = ref["path"]
        if src.is_file():
            members = [src]
        elif src.is_dir():
            members = _list_calendar_dir(src)
        else:
            notes.append(f"Calendar file not found, not included: {ref['value']}")
            return
        if src in seen:
            prefix = seen[src]
        else:
            prefix = f"calendars/{len(seen):02d}"
            seen[src] = prefix
            for m in members:
                entries.append((f"{prefix}/{m.name}", m))
        files_meta.append({"kind": ref["kind"], "index": ref["index"], "key": ref["key"],
                           "value": ref["value"], "archive": prefix,
                           "is_dir": src.is_dir(), "count": len(members)})

    def add_photos(ref: dict) -> None:
        src = ref["path"]
        if not src.is_dir():
            notes.append(f"Photo folder not found, not included: {ref['value']}")
            return
        members = _photo_files(src)
        if src in seen:
            prefix = seen[src]
        else:
            prefix = f"photos/{len(seen):02d}"
            seen[src] = prefix
            for m in members:
                entries.append((f"{prefix}/{m.relative_to(src).as_posix()}", m))
        files_meta.append({"kind": ref["kind"], "index": ref["index"], "key": ref["key"],
                           "value": ref["value"], "archive": prefix, "is_dir": True, "count": len(members)})

    for ref in calendars:
        add_calendar(ref)
    if include_photos:
        for ref in photos:
            add_photos(ref)
    elif photos:
        notes.append("Local photos are not included (tick “Include local photos” to add them).")

    hashes: list[str] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(CONFIG_NAME, config_bytes)
        for name, src in entries:
            data = src.read_bytes()
            zf.writestr(name, data)
            hashes.append(f"{_sha256(data)}  {name}")
        manifest = {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "app_version": app_version,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "includes_photos": include_photos,
            "files": files_meta,
            "password_included": bool(str(config.get("settings_password") or "").strip()),
            "notes": notes,
        }
        zf.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
        zf.writestr(HASHES, "\n".join(hashes) + ("\n" if hashes else ""))
    return buf.getvalue(), manifest


# --------------------------------------------------------------------------
# read / validate
# --------------------------------------------------------------------------

def _safe_member(name: str) -> bool:
    if not name or name.startswith(("/", "\\")) or "\\" in name or re.match(r"^[A-Za-z]:", name):
        return False
    return ".." not in name.split("/")


def parse_backup(data: bytes) -> dict[str, Any]:
    """Validate an uploaded backup (zip or plain config JSON).

    Returns {"config": dict, "manifest": dict, "files": {archive_name: bytes}, "source": "zip"|"json"}.
    """
    if not data:
        raise BackupError("the uploaded file is empty")
    if len(data) > MAX_BACKUP_BYTES:
        raise BackupError("the uploaded file is too large")
    if data[:2] == b"PK":
        return _parse_zip(data)
    stripped = data.lstrip()
    if stripped[:1] == b"{":
        obj = _load_json_bytes(stripped, "the uploaded file")
        if not isinstance(obj, dict):
            raise BackupError("the uploaded file is not a settings object")
        if isinstance(obj.get("config"), dict) and obj.get("format") == FORMAT:
            obj = obj["config"]
        _check_looks_like_config(obj)
        return {"config": obj, "manifest": {"format": FORMAT, "format_version": FORMAT_VERSION,
                                            "app_version": None, "created_at": None, "files": []},
                "files": {}, "source": "json"}
    raise BackupError("this is not a Pi Dashboard backup (expected a .zip backup or a config .json)")


def _check_looks_like_config(cfg: dict) -> None:
    known = {"port", "bind", "timezone", "clock_format", "calendars", "photos", "weather", "stocks",
             "refresh", "layout", "settings_password", "greenline_trigger", "update"}
    if not (known & set(cfg.keys())):
        raise BackupError("the uploaded file does not look like Pi Dashboard settings")
    for key, typ in (("calendars", list), ("photos", dict), ("weather", dict), ("stocks", dict), ("layout", dict)):
        if key in cfg and not isinstance(cfg[key], typ):
            raise BackupError(f"settings field “{key}” has the wrong type")


def _strip_root(names: Iterable[str]) -> str:
    names = list(names)
    if MANIFEST in names or CONFIG_NAME in names:
        return ""
    tops = {n.split("/", 1)[0] for n in names if "/" in n}
    cands = [t for t in tops if f"{t}/{MANIFEST}" in names or f"{t}/{CONFIG_NAME}" in names]
    return cands[0] + "/" if len(cands) == 1 else ""


def _parse_zip(data: bytes) -> dict[str, Any]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise BackupError(f"the uploaded zip is damaged ({exc})") from None
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if not infos or len(infos) > MAX_ENTRIES:
            raise BackupError("the zip has an unexpected number of files")
        if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
            raise BackupError("the zip unpacks to more than the safety limit")
        for info in zf.infolist():
            if not _safe_member(info.filename.rstrip("/")):
                raise BackupError(f"unsafe path in zip: {info.filename!r}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise BackupError("symbolic links are not allowed in a backup")
        prefix = _strip_root(i.filename for i in infos)
        members: dict[str, zipfile.ZipInfo] = {i.filename[len(prefix):]: i for i in infos if i.filename.startswith(prefix)}
        if MANIFEST not in members:
            raise BackupError("this zip is not a Pi Dashboard backup (no manifest.json). "
                              "A release zip is not a backup; use Download backup in Settings.")
        if zf.getinfo(prefix + MANIFEST).file_size > MAX_CONFIG_BYTES:
            raise BackupError("manifest.json is too large")
        manifest = _load_json_bytes(zf.read(prefix + MANIFEST), "manifest.json")
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BackupError("this zip is not a Pi Dashboard backup")
        try:
            fv = int(manifest.get("format_version") or 1)
        except (TypeError, ValueError):
            fv = 1
        if fv > FORMAT_VERSION:
            raise BackupError(f"this backup was made by a newer Pi Dashboard (backup format {fv}); update first")
        if CONFIG_NAME not in members:
            raise BackupError("the backup has no config.json")
        if zf.getinfo(prefix + CONFIG_NAME).file_size > MAX_CONFIG_BYTES:
            raise BackupError("config.json in the backup is too large")
        config = _load_json_bytes(zf.read(prefix + CONFIG_NAME), "config.json in the backup")
        if not isinstance(config, dict):
            raise BackupError("config.json in the backup is not a settings object")
        _check_looks_like_config(config)

        expected: dict[str, str] = {}
        if HASHES in members:
            for line in zf.read(prefix + HASHES).decode("utf-8", "replace").splitlines():
                parts = line.split("  ", 1)
                if len(parts) == 2:
                    expected[parts[1]] = parts[0].strip().lower()
        files: dict[str, bytes] = {}
        for name, info in members.items():
            if not (name.startswith("calendars/") or name.startswith("photos/")):
                continue
            try:
                body = zf.read(info)
            except (zipfile.BadZipFile, OSError, EOFError) as exc:
                raise BackupError(f"the backup is damaged ({name}: {exc})") from None
            if name in expected and _sha256(body) != expected[name]:
                raise BackupError(f"the backup is damaged (checksum mismatch for {name})")
            files[name] = body
        for entry in manifest.get("files") or []:
            if isinstance(entry, dict):
                arch = str(entry.get("archive") or "")
                if arch and not _safe_member(arch):
                    raise BackupError("unsafe path in the backup manifest")
    return {"config": config, "manifest": manifest, "files": files, "source": "zip"}


# --------------------------------------------------------------------------
# summary + apply
# --------------------------------------------------------------------------

def summarize(parsed: dict[str, Any], defaults: dict[str, Any], current: dict[str, Any], deep_merge) -> dict[str, Any]:
    cfg = parsed["config"]
    files = parsed["files"]
    manifest = parsed.get("manifest") or {}
    cal_files = [n for n in files if n.startswith("calendars/")]
    photo_files = [n for n in files if n.startswith("photos/")]
    new_keys = sorted(k for k in defaults if k not in cfg)
    cals = cfg.get("calendars") if isinstance(cfg.get("calendars"), list) else []
    return {
        "app_version": manifest.get("app_version"),
        "created_at": manifest.get("created_at"),
        "source": parsed.get("source"),
        "calendars": len(cals),
        "calendar_files": len(cal_files),
        "photo_files": len(photo_files),
        "photo_bytes": sum(len(files[n]) for n in photo_files),
        "includes_photos": bool(photo_files),
        "password_included": bool(str(cfg.get("settings_password") or "").strip()),
        "current_password_set": bool(str(current.get("settings_password") or "").strip()),
        "filled_from_defaults": new_keys,
        "timezone": cfg.get("timezone"),
    }


def _same_file(path: Path, data: bytes) -> bool:
    try:
        return path.is_file() and path.read_bytes() == data
    except OSError:
        return False


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 500):
        cand = path.with_name(f"{path.stem}-{i}{path.suffix}") if path.suffix else path.with_name(f"{path.name}-{i}")
        if not cand.exists():
            return cand
    return path.with_name(f"{path.name}-{int(time.time())}")


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".restore-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def redirect_outside_paths(parsed: dict[str, Any], config_dir: Path) -> list[str]:
    """Backup entries whose path is absolute and outside the install dir (e.g.
    another user name after a reflash) are pointed at calendars/ or photos/restore
    inside the install dir instead, so nothing is written elsewhere."""
    notes: list[str] = []
    cals, photos = local_references(parsed["config"], config_dir)
    for ref in cals + photos:
        raw = ref["value"]
        if not Path(raw).expanduser().is_absolute() or _is_within(ref["path"], config_dir):
            continue
        if ref["kind"] == "calendar":
            new = "calendars/" + (ref["path"].name if ref["path"].suffix else "restored")
        else:
            new = "photos/restore"
        _set_ref(parsed["config"], ref, new)
        notes.append(f"{raw} is outside this install; using {new} instead")
    return notes


def plan_and_apply_files(
    parsed: dict[str, Any],
    new_config: dict[str, Any],
    config_dir: Path,
) -> list[dict[str, Any]]:
    """Write the backup's calendar/photo files and repoint the config if needed.

    Existing, different files are never overwritten: the backup copy gets a
    new name and the restored config points at it.
    """
    manifest = parsed.get("manifest") or {}
    files = parsed["files"]
    results: list[dict[str, Any]] = []
    backup_cals, backup_photos = local_references(parsed["config"], config_dir)
    refs = {(r["kind"], r["index"]): r for r in backup_cals + backup_photos}

    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        ref = refs.get((entry.get("kind"), entry.get("index")))
        if ref is None or _get_ref(new_config, ref) is None:
            continue
        arch = str(entry.get("archive") or "").strip("/")
        members = {n[len(arch) + 1:]: b for n, b in files.items() if n.startswith(arch + "/")}
        if not members:
            results.append({"kind": entry.get("kind"), "value": ref["value"], "action": "not in backup"})
            continue
        if entry.get("kind") == "calendar":
            for rel, body in members.items():
                if Path(rel).suffix.lower() not in CALENDAR_EXTENSIONS:
                    continue
                written = _restore_one_file(ref, rel, body, entry, config_dir, new_config)
                results.append(written)
        else:
            results.append(_restore_photo_folder(ref, members, config_dir, new_config))
    return results


def _restore_one_file(ref, rel, body, entry, config_dir: Path, new_config) -> dict:
    target = ref["path"]
    if entry.get("is_dir"):
        target = target / rel
    if target.exists() and not _same_file(target, body):
        target = _unique(target)
        _write_atomic(target, body)
        if not entry.get("is_dir"):
            _set_ref(new_config, ref, _config_value_for(target, config_dir, ref["value"]))
        return {"kind": "calendar", "value": ref["value"], "action": f"saved as {target.name} (existing file kept)"}
    if _same_file(target, body):
        return {"kind": "calendar", "value": ref["value"], "action": "already present"}
    _write_atomic(target, body)
    return {"kind": "calendar", "value": ref["value"], "action": "restored"}


def _config_value_for(path: Path, config_dir: Path, original: str) -> str:
    """Keep the style of the original value: relative if it was relative and inside config_dir."""
    if not Path(original).expanduser().is_absolute():
        try:
            return path.resolve().relative_to(config_dir.resolve()).as_posix()
        except ValueError:
            pass
    return str(path)


def _merge_into(folder: Path, members: dict[str, bytes]) -> tuple[int, int]:
    added = same = 0
    for rel, body in members.items():
        if not _safe_member(rel) or Path(rel).suffix.lower() not in PHOTO_EXTENSIONS:
            continue
        dest = folder / rel
        if _same_file(dest, body):
            same += 1
            continue
        if dest.exists():
            dest = _unique(dest)
        _write_atomic(dest, body)
        added += 1
    return added, same


def _restore_photo_folder(ref, members: dict[str, bytes], config_dir: Path, new_config) -> dict:
    target = ref["path"]
    if target.exists() and not target.is_dir():
        target = _unique(target)
    target.mkdir(parents=True, exist_ok=True)
    added, same = _merge_into(target, members)
    return {"kind": "photos", "value": ref["value"], "action": f"{added} photo(s) restored, {same} already present"}


# --------------------------------------------------------------------------
# local snapshots
# --------------------------------------------------------------------------

def snapshot_dir(config_path: Path) -> Path:
    return config_path.parent / SNAPSHOT_DIR_NAME


_SNAP_RE = re.compile(r"^config-(\d{8}-\d{6})(?:-(\d+))?\.json$")
_SEQ_FILE = ".seq"


def list_snapshots(config_path: Path) -> list[dict[str, Any]]:
    d = snapshot_dir(config_path)
    out: list[dict[str, Any]] = []
    if not d.is_dir():
        return out
    for p in d.iterdir():
        if not _SNAP_RE.match(p.name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        info: dict[str, Any] = {"name": p.name, "size": st.st_size, "saved_at": st.st_mtime, "_mtime_ns": st.st_mtime_ns}
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                info["calendars"] = len(cfg.get("calendars") or []) if isinstance(cfg.get("calendars"), list) else 0
                info["timezone"] = cfg.get("timezone")
        except (OSError, ValueError):
            info["invalid"] = True
        out.append(info)
    out.sort(key=lambda s: _snap_sort_key(s["name"], s["_mtime_ns"]), reverse=True)
    for s in out:
        s.pop("_mtime_ns", None)
    return out


def _next_seq(d: Path) -> int:
    seq_path = d / _SEQ_FILE
    try:
        seq = int(seq_path.read_text().strip())
    except (OSError, ValueError):
        seq = 0
        # Older snapshots without a sequence: continue after however many exist.
        try:
            seq = sum(1 for p in d.iterdir() if _SNAP_RE.match(p.name))
        except OSError:
            pass
    seq += 1
    try:
        seq_path.write_text(str(seq))
    except OSError:
        pass
    return seq


def _snap_sort_key(name: str, mtime_ns: int) -> tuple:
    m = _SNAP_RE.match(name)
    seq = int(m.group(2)) if m and m.group(2) else 0
    stamp = m.group(1) if m else ""
    return (seq, stamp, mtime_ns, name)


def snapshot_current(config_path: Path, keep: int = SNAPSHOT_KEEP) -> Path | None:
    """Copy the current config.json into .snapshots/ (skipping identical repeats)."""
    if not config_path.exists():
        return None
    data = config_path.read_bytes()
    digest = _sha256(data)
    d = snapshot_dir(config_path)
    with _LOCK:
        if _LAST_SNAPSHOT_HASH.get(str(config_path)) == digest:
            return None
        existing = list_snapshots(config_path)
        if existing:
            try:
                if _sha256((d / existing[0]["name"]).read_bytes()) == digest:
                    _LAST_SNAPSHOT_HASH[str(config_path)] = digest
                    return None
            except OSError:
                pass
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        seq = _next_seq(d)
        # The sequence number orders snapshots even when several are written in
        # the same second (file mtimes can tie on some filesystems).
        target = d / f"config-{stamp}-{seq:06d}.json"
        while target.exists():
            seq += 1
            target = d / f"config-{stamp}-{seq:06d}.json"
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        _LAST_SNAPSHOT_HASH[str(config_path)] = digest
        snaps = list_snapshots(config_path)
        for old in snaps[keep:]:
            try:
                (d / old["name"]).unlink()
            except OSError:
                pass
        return target


def read_snapshot(config_path: Path, name: str) -> dict[str, Any]:
    if not _SNAP_RE.match(name or ""):
        raise BackupError("unknown snapshot")
    p = snapshot_dir(config_path) / name
    if not p.is_file():
        raise BackupError("that snapshot no longer exists")
    cfg = _load_json_bytes(p.read_bytes(), "the snapshot")
    if not isinstance(cfg, dict):
        raise BackupError("the snapshot is not a settings object")
    return cfg


def copy_replace(src: Path, dst: Path) -> None:
    shutil.copy2(src, dst)
