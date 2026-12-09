"""Clones or updates the course repo in the sources volume, then exits.

If the update fails but an older copy exists, that copy is used.
"""

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("fetcher")

SOURCES_DIR = Path(os.environ.get("SOURCES_DIR", "/sources"))
REPO_URL = os.environ.get("REPO_URL", "https://github.com/maeddes/hft-26-winter.git")
REPO_BRANCH = os.environ.get("REPO_BRANCH", "main")
REPO_DIR = SOURCES_DIR / "repo"
MANIFEST = SOURCES_DIR / "repo.json"


def git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=300
    )
    return result.stdout.strip()


def sync_repo() -> tuple[str | None, str]:
    """Returns (previous commit, current commit)."""
    if (REPO_DIR / ".git").exists():
        before = git("rev-parse", "HEAD", cwd=REPO_DIR)
        git("fetch", "--depth", "1", "origin", REPO_BRANCH, cwd=REPO_DIR)
        # the volume is just a cache, so mirror the remote exactly
        git("reset", "--hard", f"origin/{REPO_BRANCH}", cwd=REPO_DIR)
    else:
        before = None
        REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "--depth", "1", "--branch", REPO_BRANCH, REPO_URL, str(REPO_DIR))
    return before, git("rev-parse", "HEAD", cwd=REPO_DIR)


def main() -> int:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        before, after = sync_repo()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        if (REPO_DIR / ".git").exists():
            log.warning("Sync failed, keeping the existing copy: %s %s", exc, stderr.strip())
            return 0
        log.error("Initial clone failed: %s %s", exc, stderr.strip())
        return 1

    web_url = REPO_URL.removesuffix(".git")
    manifest = {
        "repo_url": REPO_URL,
        "web_url": web_url,
        "branch": REPO_BRANCH,
        "commit": after,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(MANIFEST)  # atomic, nobody reads a half-written file

    if before == after:
        log.info("Repository unchanged at %s", after[:10])
    else:
        log.info("Repository updated %s -> %s", (before or "none")[:10], after[:10])
    return 0


if __name__ == "__main__":
    sys.exit(main())
