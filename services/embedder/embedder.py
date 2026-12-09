"""Indexes the fetched repo into Qdrant, then exits.

Safe to rerun: unchanged files (same SHA-256) are skipped. For a changed file
the new chunks are written before the old ones are deleted, so queries never
see it missing. Files that left the repo are removed from the index.
"""

import fnmatch
import hashlib
import json
import logging
import sys
import uuid
from pathlib import Path

import redis

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    VectorParams,
)

import ragcommon as rc
from chunking import chunk_markdown

log = logging.getLogger("embedder")

SOURCES_DIR = Path(rc.env("SOURCES_DIR", "/sources"))
REPO_DIR = SOURCES_DIR / "repo"
REPO_INCLUDE = [p.strip() for p in rc.env(
    "REPO_INCLUDE", "README.md,tutorials/*.md,code/README.md,code/TWELVE-FACTOR.md").split(",")]
POINT_NAMESPACE = uuid.UUID("7b0c6f3e-2f7a-4f0e-9a51-6f1d2c3b4a59")


def source_type(rel_path: str) -> str:
    if rel_path == "README.md":
        return "notes"
    if rel_path.startswith("tutorials/"):
        return "tutorial"
    return "docs"


def ensure_collection(client: QdrantClient, name: str) -> None:
    if client.collection_exists(name):
        return
    dim = len(rc.embed(["dimension probe"])[0])
    log.info("Creating collection %s (dim=%d, cosine)", name, dim)
    client.create_collection(name, vectors_config=VectorParams(size=dim, distance=Distance.COSINE))
    client.create_payload_index(name, "source_id", PayloadSchemaType.KEYWORD)


def by_source(source_id: str) -> Filter:
    return Filter(must=[FieldCondition(key="source_id", match=MatchValue(value=source_id))])


def indexed_checksum(client: QdrantClient, collection: str, source_id: str) -> str | None:
    points, _ = client.scroll(collection, scroll_filter=by_source(source_id), limit=1,
                              with_payload=["checksum"])
    return points[0].payload.get("checksum") if points else None


def indexed_sources(client: QdrantClient, collection: str) -> set[str]:
    sources, offset = set(), None
    while True:
        points, offset = client.scroll(collection, limit=1000, offset=offset,
                                       with_payload=["source_id"])
        sources.update(p.payload["source_id"] for p in points)
        if offset is None:
            return sources


def repo_files() -> list[Path]:
    files = []
    for path in sorted(REPO_DIR.rglob("*.md")):
        rel = path.relative_to(REPO_DIR).as_posix()
        if any(fnmatch.fnmatchcase(rel, pattern) for pattern in REPO_INCLUDE):
            files.append(path)
    return files


def index_file(client: QdrantClient, collection: str, path: Path, manifest: dict) -> int:
    rel = path.relative_to(REPO_DIR).as_posix()
    source_id = f"repo:{rel}"
    raw = path.read_bytes()
    checksum = hashlib.sha256(raw).hexdigest()
    if indexed_checksum(client, collection, source_id) == checksum:
        log.info("unchanged  %s", rel)
        return 0

    title, chunks = chunk_markdown(raw.decode("utf-8"), doc_title=rel)
    if rel == "README.md":
        title = "Lecture notes"  # the README is the log of all sessions
    if not chunks:
        log.warning("no chunks  %s", rel)
        return 0
    vectors = rc.embed([c.text for c in chunks])
    file_url = f"{manifest['web_url']}/blob/{manifest['branch']}/{rel}"
    points = [
        PointStruct(
            id=str(uuid.uuid5(POINT_NAMESPACE, f"{source_id}:{checksum}:{i}")),
            vector=vector,
            payload={
                "source_id": source_id,
                "source_type": source_type(rel),
                "checksum": checksum,
                "chunk_index": i,
                "title": title,
                "section": chunk.section,
                "session_date": chunk.session_date,
                "url": f"{file_url}#{chunk.anchor}" if chunk.anchor else file_url,
                "commit": manifest["commit"],
                "text": chunk.text,
            },
        )
        for i, (chunk, vector) in enumerate(zip(chunks, vectors))
    ]
    client.upsert(collection, points=points, wait=True)
    # delete the old version only once the new one is in
    client.delete(collection, wait=True, points_selector=FilterSelector(filter=Filter(
        must=[FieldCondition(key="source_id", match=MatchValue(value=source_id))],
        must_not=[FieldCondition(key="checksum", match=MatchValue(value=checksum))],
    )))
    log.info("indexed    %s (%d chunks)", rel, len(points))
    return len(points)


def main() -> int:
    rc.setup_logging()
    manifest_path = SOURCES_DIR / "repo.json"
    if not manifest_path.exists():
        log.error("No %s – did the fetcher run?", manifest_path)
        return 1
    manifest = json.loads(manifest_path.read_text())

    client = QdrantClient(url=rc.QDRANT_URL, timeout=60)
    collection = rc.collection_name()
    ensure_collection(client, collection)

    present, total, removed = set(), 0, 0
    for path in repo_files():
        present.add(f"repo:{path.relative_to(REPO_DIR).as_posix()}")
        total += index_file(client, collection, path, manifest)

    for stale in sorted(s for s in indexed_sources(client, collection)
                        if s.startswith("repo:") and s not in present):
        client.delete(collection, wait=True, points_selector=FilterSelector(filter=by_source(stale)))
        log.info("removed    %s", stale)
        removed += 1

    count = client.count(collection, exact=True).count
    version = bump_corpus_version(changed=total > 0 or removed > 0)
    log.info("Done: %d new chunks, %d sources removed, %d chunks in %s, commit %s, corpus version %s",
             total, removed, count, collection, manifest["commit"][:10], version)
    return 0


def bump_corpus_version(changed: bool) -> str | None:
    """A new corpus version invalidates all cached answers.

    If Redis is down, indexing still succeeds. Cached answers can then be stale
    until their TTL runs out.
    """
    try:
        r = redis.Redis.from_url(rc.REDIS_URL, socket_timeout=5)
        if changed:
            return str(r.incr(rc.CORPUS_VERSION_KEY))
        r.setnx(rc.CORPUS_VERSION_KEY, 1)
        return r.get(rc.CORPUS_VERSION_KEY).decode()
    except redis.RedisError as exc:
        log.error("Could not update the corpus version in Redis: %s. Cached answers may "
                  "be stale until their TTL expires.", exc)
        return None


if __name__ == "__main__":
    sys.exit(main())
