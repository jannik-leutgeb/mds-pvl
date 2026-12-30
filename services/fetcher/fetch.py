"""Mirrors the course repo and the Drive PDFs into the sources volume.

Runs every SYNC_INTERVAL seconds, or right away on POST /sync, and publishes one
event per changed file to the rag:ingest stream. On startup it publishes
everything once, which also rebuilds a wiped index. A source that can't be
listed is skipped, so a network error never deletes anything.
"""

import fnmatch
import hashlib
import json
import logging
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import redis
import requests
from prometheus_client import Counter, Gauge, Histogram, start_http_server

import ragcommon as rc

log = logging.getLogger("fetcher")

SOURCES_DIR = Path(rc.env("SOURCES_DIR", "/sources"))
MANIFEST = SOURCES_DIR / "manifest.json"
TRANSCRIPTS_DIR = SOURCES_DIR / "transcripts"  # written by the transcriber
SYNC_INTERVAL = int(rc.env("SYNC_INTERVAL", "900"))

REPO_URL = rc.env("REPO_URL", "https://github.com/maeddes/hft-26-winter.git")
REPO_BRANCH = rc.env("REPO_BRANCH", "main") or "HEAD"  # HEAD = default branch
REPO_DIR = SOURCES_DIR / "repo"
REPO_INCLUDE = [p.strip() for p in rc.env(
    "REPO_INCLUDE", "README.md,tutorials/*.md,code/README.md,code/TWELVE-FACTOR.md").split(",")]

GDRIVE_FOLDER_ID = rc.env("GDRIVE_FOLDER_ID", "")
GDRIVE_API_KEY = rc.env("GDRIVE_API_KEY", "")
GDRIVE_API_URL = rc.env("GDRIVE_API_URL", "https://www.googleapis.com/drive/v3").rstrip("/")
FETCH_VIDEO = rc.env("FETCH_VIDEO", "false").lower() == "true"
DRIVE_DIR = SOURCES_DIR / "drive"
# Without an API key, the slides are read from DRIVE_PATH, mounted here in every service
LOCAL_DRIVE = SOURCES_DIR / "local"
# slides and recordings are separate sources, so the slides never wait for video downloads
KINDS = {"pdf": ("drive", "application/pdf", ".pdf"), "video": ("recording", "video/mp4", ".mp4")}

RUNS = Counter("fetch_runs_total", "Sync runs per source", ["source", "status"])
CHANGES = Counter("fetch_changes_total", "Detected changes", ["source", "change"])
DURATION = Histogram("fetch_duration_seconds", "Time per source sync", ["source"],
                     buckets=(0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600))
LAST_SUCCESS = Gauge("fetch_last_success_timestamp_seconds", "Last successful sync", ["source"])
FILES = Gauge("fetch_files", "Files currently mirrored", ["source"])

stopping = False


class SourceUnavailable(Exception):
    pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def session_date(name: str) -> str | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2})", name)
    return m.group(1) if m else None


# lowercase file names with fixed acronymes, not regex
ACRONYMS = {w.lower(): w for w in ["API", "APIs", "CAP", "CNCF", "CRUD", "gRPC", "HTTP", "IDE", "IDEs",
                                   "JSON", "K8s", "REST", "SQL", "VM", "VMs"]}


def display_title(name: str) -> str:
    """'2026-11-20_cloud-native-theory.pdf' -> 'Cloud native theory'."""
    stem = re.sub(r"(\.pptx|\.key)?\.pdf$|\.mp4$", "", name, flags=re.I)
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}[ _-]*", "", stem)
    stem = re.sub(r"^\d{1,2}[_-]", "", stem)  # part number
    if " " not in stem:
        stem = re.sub(r"[_-]+", " ", stem)
        stem = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stem)  # CamelCase
    stem = re.sub(r"[A-Za-z0-9]+", lambda m: ACRONYMS.get(m.group().lower(), m.group()), stem)
    return (stem[:1].upper() + stem[1:]).strip() or name


def git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                            text=True, timeout=300)
    return result.stdout.strip()


def repo_source_type(rel: str) -> str:
    if rel == "README.md":
        return "notes"
    if rel.lower().endswith(".pdf"):
        return "slides"
    if rel.startswith("tutorials/"):
        return "tutorial"
    return "docs"


def list_repo() -> dict[str, dict]:
    try:
        if (REPO_DIR / ".git").exists():
            git("fetch", "--depth", "1", "origin", REPO_BRANCH, cwd=REPO_DIR)
            # FETCH_HEAD works for branch names and for HEAD
            git("reset", "--hard", "FETCH_HEAD", cwd=REPO_DIR)
        else:
            REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
            branch = [] if REPO_BRANCH == "HEAD" else ["--branch", REPO_BRANCH]
            git("clone", "--depth", "1", *branch, REPO_URL, str(REPO_DIR))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = (getattr(exc, "stderr", "") or "").strip()
        if not (REPO_DIR / ".git").exists():
            raise SourceUnavailable(f"clone failed: {detail or exc}") from exc
        log.warning("git sync failed, using the existing copy: %s", detail or exc)

    commit = git("rev-parse", "HEAD", cwd=REPO_DIR)
    web_url = REPO_URL.removesuffix(".git")
    files = {}
    for path in sorted(p for p in REPO_DIR.rglob("*") if p.is_file() and ".git" not in p.parts):
        rel = path.relative_to(REPO_DIR).as_posix()
        if not any(fnmatch.fnmatchcase(rel, pattern) for pattern in REPO_INCLUDE):
            continue
        files[f"repo:{rel}"] = {
            "kind": "pdf" if rel.lower().endswith(".pdf") else "markdown",
            "path": f"repo/{rel}",
            "checksum": sha256(path),
            "title": display_title(path.name) if rel.lower().endswith(".pdf") else rel,
            "source_type": repo_source_type(rel),
            "session_date": session_date(path.name) or "",
            "url": f"{web_url}/blob/{REPO_BRANCH}/{quote(rel)}",
            "commit": commit,
        }
    log.info("repo: %d files at %s", len(files), commit[:10])
    return files


def drive_get(url: str, **kwargs) -> requests.Response:
    # key in a header, so it never shows up in a logged URL
    response = requests.get(url, headers={"X-Goog-Api-Key": GDRIVE_API_KEY}, timeout=60, **kwargs)
    if response.status_code != 200:
        raise SourceUnavailable(f"Drive API answered {response.status_code} for {url.split('?')[0]}")
    return response


def md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def list_drive(previous: dict[str, dict], kind: str) -> dict[str, dict]:
    prefix, mime, suffix = KINDS[kind]
    if not GDRIVE_FOLDER_ID:
        raise SourceUnavailable("GDRIVE_FOLDER_ID not set")
    listing, token = [], None
    while True:
        params = {"q": f"'{GDRIVE_FOLDER_ID}' in parents and trashed = false and mimeType = '{mime}'",
                  "pageSize": 1000,
                  "fields": "nextPageToken, files(id, name, mimeType, md5Checksum, modifiedTime, size)"}
        if token:
            params["pageToken"] = token
        try:
            page = drive_get(f"{GDRIVE_API_URL}/files", params=params).json()
        except requests.RequestException as exc:
            raise SourceUnavailable(f"Drive listing failed: {type(exc).__name__}") from exc
        listing += page.get("files", [])
        token = page.get("nextPageToken")
        if not token:
            break

    DRIVE_DIR.mkdir(parents=True, exist_ok=True)
    files = {}
    for f in listing:
        source_id = f"{prefix}:{f['id']}"
        local = DRIVE_DIR / f"{f['id']}{suffix}"
        known = previous.get(source_id, {})
        entry = {
            "kind": kind,
            "path": f"drive/{local.name}",
            "md5": f.get("md5Checksum"),
            "title": display_title(f["name"]),
            "source_type": "slides" if kind == "pdf" else "recording",
            "session_date": session_date(f["name"]) or "",
            "url": f"https://drive.google.com/file/d/{f['id']}/view",
            "name": f["name"],
        }
        if known.get("md5") == entry["md5"] and local.is_file():
            files[source_id] = {**entry, "checksum": known["checksum"]}  # unchanged: no download
            continue
        # downloaded before the fetcher was restarted, but not in the manifest yet
        if not (local.is_file() and md5(local) == entry["md5"]):
            try:
                download(f["id"], local)
            except (requests.RequestException, SourceUnavailable) as exc:
                log.warning("%s: download of %s failed, retrying next run: %s", prefix, f["name"], exc)
                if known and local.is_file():
                    files[source_id] = known  # keep the old version for now
                continue
            log.info("%s: downloaded %s", prefix, f["name"])
        files[source_id] = {**entry, "checksum": sha256(local)}
    log.info("%s: %d files", prefix, len(files))
    return files


def list_local_drive(previous: dict[str, dict], kind: str) -> dict[str, dict]:
    prefix, _, suffix = KINDS[kind]
    if not LOCAL_DRIVE.is_dir():
        raise SourceUnavailable(f"no GDRIVE_API_KEY and {LOCAL_DRIVE} is not mounted")
    folder_url = f"https://drive.google.com/drive/folders/{GDRIVE_FOLDER_ID}" if GDRIVE_FOLDER_ID else ""
    files = {}
    for path in sorted(LOCAL_DRIVE.iterdir()):
        if path.suffix.lower() != suffix or not path.is_file() or path.name.startswith("."):
            continue
        source_id = f"{prefix}:local-" + hashlib.sha1(path.name.encode()).hexdigest()[:12]
        stat = path.stat()
        entry = {
            "kind": kind,
            "path": f"local/{path.name}",
            "stamp": f"{stat.st_size}:{stat.st_mtime_ns}",
            "title": display_title(path.name),
            "source_type": "slides" if kind == "pdf" else "recording",
            "session_date": session_date(path.name) or "",
            "url": folder_url,
            "name": path.name,
        }
        known = previous.get(source_id, {})
        # hash only what changed; size and mtime are enough to tell
        checksum = known["checksum"] if known.get("stamp") == entry["stamp"] else sha256(path)
        files[source_id] = {**entry, "checksum": checksum}
    log.info("%s: %d files in %s", prefix, len(files), LOCAL_DRIVE)
    return files


def download(file_id: str, target: Path) -> None:
    tmp = target.with_suffix(target.suffix + ".part")
    with drive_get(f"{GDRIVE_API_URL}/files/{file_id}", params={"alt": "media"}, stream=True) as r:
        with tmp.open("wb") as out:
            for block in r.iter_content(1 << 20):
                out.write(block)
    tmp.replace(target)  # atomic


def publish(r: redis.Redis, event: dict) -> None:
    video = event.get("op") == "upsert" and event.get("kind") == "video"
    r.xadd(rc.TRANSCRIBE_STREAM if video else rc.INGEST_STREAM,
           {k: v for k, v in event.items() if v is not None}, maxlen=10000, approximate=True)


def remove_orphan_transcripts(recordings: dict[str, dict]) -> None:
    """Transcripts are named after the video's checksum, so a deleted or changed
    video leaves its old one behind."""
    keep = {entry["checksum"][:16] for entry in recordings.values()}
    for path in TRANSCRIPTS_DIR.glob("*.json"):
        if path.name.split("-", 1)[0] not in keep:
            path.unlink(missing_ok=True)
            log.info("recording: removed orphan transcript %s", path.name)


def sync(r: redis.Redis, full: bool) -> None:
    manifest = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    drive = list_drive if GDRIVE_API_KEY else list_local_drive
    sources = {"repo": lambda prev: list_repo(), "drive": lambda prev: drive(prev, "pdf")}
    if FETCH_VIDEO:
        sources["recording"] = lambda prev: drive(prev, "video")

    for name, lister in sources.items():
        prefix = f"{name}:"
        previous = {k: v for k, v in manifest.items() if k.startswith(prefix)}
        started = time.perf_counter()
        try:
            current = lister(previous)
        except SourceUnavailable as exc:
            RUNS.labels(name, "skipped").inc()
            log.warning("%s: skipped, index left as it is: %s", name, exc)
            r.hset(rc.FETCH_STATUS_KEY, name, json.dumps(
                {"status": "skipped", "reason": str(exc), "at": now()}))
            continue
        except Exception:
            RUNS.labels(name, "error").inc()
            log.exception("%s: sync failed", name)
            continue

        changed = new = 0
        for source_id, entry in current.items():
            before = previous.get(source_id)
            is_new = before is None
            is_changed = not is_new and (before["checksum"] != entry["checksum"]
                                         or rc.meta(before) != rc.meta(entry))
            new += is_new
            changed += is_changed
            if full or is_new or is_changed:
                publish(r, {"op": "upsert", "source_id": source_id, **{
                    k: v for k, v in entry.items() if k not in ("md5", "stamp", "name")}})
        deleted = [s for s in previous if s not in current]
        for source_id in deleted:
            publish(r, {"op": "delete", "source_id": source_id})
            local = SOURCES_DIR / previous[source_id]["path"]
            if previous[source_id]["path"].startswith("drive/") and local.is_file():
                local.unlink()  # our own download, not a file in DRIVE_PATH
        # cleans up whatever a lost event or a wiped manifest left behind
        publish(r, {"op": "reconcile", "prefix": prefix, "keep": json.dumps(sorted(current))})
        if name == "recording":
            remove_orphan_transcripts(current)

        for source_id in previous:
            manifest.pop(source_id)
        manifest.update(current)
        write_manifest(manifest)  # after publishing, so a crash means duplicates, not lost events

        CHANGES.labels(name, "new").inc(new)
        CHANGES.labels(name, "changed").inc(changed)
        CHANGES.labels(name, "deleted").inc(len(deleted))
        RUNS.labels(name, "ok").inc()
        DURATION.labels(name).observe(time.perf_counter() - started)
        LAST_SUCCESS.labels(name).set_to_current_time()
        FILES.labels(name).set(len(current))
        r.hset(rc.FETCH_STATUS_KEY, name, json.dumps(
            {"status": "ok", "files": len(current), "new": new, "changed": changed,
             "deleted": len(deleted), "at": now()}))
        log.info("%s: %d new, %d changed, %d deleted%s", name, new, changed, len(deleted),
                 " (full resync published)" if full else "")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_manifest(manifest: dict) -> None:
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    tmp.replace(MANIFEST)


def main() -> int:
    rc.setup_logging()
    once = "--once" in sys.argv

    def stop(*_):
        global stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)

    if not once:
        start_http_server(rc.METRICS_PORT)
    # start at 0, otherwise rate() misses the first event
    for name in ("repo", "drive", *(["recording"] if FETCH_VIDEO else [])):
        for status in ("ok", "skipped", "error"):
            RUNS.labels(name, status)
        for change in ("new", "changed", "deleted"):
            CHANGES.labels(name, change)
    log.info("Drive: %s", "Drive API" if GDRIVE_API_KEY else f"local folder {LOCAL_DRIVE} (no GDRIVE_API_KEY)")
    # must be longer than the 5 s BLPOP below, redis-py would use the connect timeout
    r = redis.Redis.from_url(rc.REDIS_URL, decode_responses=True, socket_connect_timeout=5,
                             socket_timeout=30)
    full = True
    while not stopping:
        try:
            sync(r, full=full)
            full = False
        except redis.RedisError as exc:
            log.error("Redis unavailable, retrying in 10 s: %s", exc)
            time.sleep(10)
            continue
        if once:
            break
        try:
            # wait for the interval or a sync request, in short slices for SIGTERM
            deadline = time.monotonic() + SYNC_INTERVAL
            while not stopping and time.monotonic() < deadline:
                if r.blpop([rc.FETCH_TRIGGER_KEY], timeout=min(5, SYNC_INTERVAL)):
                    log.info("Sync requested")
                    r.delete(rc.FETCH_TRIGGER_KEY)  # several requests, one sync
                    break
        except redis.RedisError as exc:
            log.error("Redis unavailable: %s", exc)
            time.sleep(10)
    return 0


if __name__ == "__main__":
    sys.exit(main())
