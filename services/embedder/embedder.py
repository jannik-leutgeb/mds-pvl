"""Worker that reads change events from the rag:ingest stream and updates Qdrant.

Replicas share the stream through a consumer group (see streamworker). Events
can arrive twice, so everything here must be safe to repeat: a file whose
checksum and metadata are already indexed is skipped.
"""

import hashlib
import json
import logging
import signal
import sys
import time
import uuid
from pathlib import Path

import httpx
import redis
import requests
from prometheus_client import Counter, start_http_server
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException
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
from slides import SLIDES_VERSION, chunk_pdf
from streamworker import Stale, StreamWorker, lock
from transcripts import chunk_transcript

log = logging.getLogger("embedder")

SOURCES_DIR = Path(rc.env("SOURCES_DIR", "/sources"))
POINT_NAMESPACE = uuid.UUID("7b0c6f3e-2f7a-4f0e-9a51-6f1d2c3b4a59")
TRANSIENT = (requests.ConnectionError, requests.Timeout, redis.ConnectionError,
             redis.TimeoutError, redis.exceptions.LockError, ResponseHandlingException,
             httpx.TransportError)

CHUNKS_WRITTEN = Counter("ingest_chunks_written_total", "Chunks embedded and written", ["kind"])


def by_source(source_id: str) -> Filter:
    return Filter(must=[FieldCondition(key="source_id", match=MatchValue(value=source_id))])


def ensure_collection(client: QdrantClient, name: str) -> None:
    if client.collection_exists(name):
        return
    dim = len(rc.embed(["dimension probe"])[0])
    log.info("Creating collection %s (dim=%d, cosine)", name, dim)
    client.create_collection(name, vectors_config=VectorParams(size=dim, distance=Distance.COSINE))
    client.create_payload_index(name, "source_id", PayloadSchemaType.KEYWORD)


def indexed(client: QdrantClient, collection: str, source_id: str) -> dict | None:
    """Checksum and metadata hash of the indexed version, None if not indexed."""
    points, _ = client.scroll(collection, scroll_filter=by_source(source_id), limit=1,
                              with_payload=["checksum", "meta"])
    return points[0].payload if points else None


def meta_hash(ev: dict) -> str:
    meta = rc.meta(ev)
    if ev["kind"] == "pdf":
        meta["slides_version"] = SLIDES_VERSION
    return hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()[:16]


def indexed_sources(client: QdrantClient, collection: str) -> set[str]:
    sources, offset = set(), None
    while True:
        points, offset = client.scroll(collection, limit=1000, offset=offset,
                                       with_payload=["source_id"])
        sources.update(p.payload["source_id"] for p in points)
        if offset is None:
            return sources


def build_points(ev: dict, raw: bytes, checksum: str) -> list[PointStruct]:
    """Chunk and embed one file."""
    source_id = ev["source_id"]
    base = {"source_id": source_id, "checksum": checksum, "meta": meta_hash(ev), "title": ev["title"],
            "source_type": ev.get("source_type") or "docs",
            "session_date": ev.get("session_date") or None, "commit": ev.get("commit") or None}

    if ev["kind"] == "pdf":
        slides = chunk_pdf(raw, ev["title"])
        texts = [s.text for s in slides]
        payloads = [{**base, "section": s.section, "page": s.page, "path": ev["path"],
                     "url": ev["url"], "text": s.text} for s in slides]
    elif ev["kind"] == "transcript":
        clips = chunk_transcript(json.loads(raw)["segments"], ev["title"])
        texts = [c.text for c in clips]
        payloads = [{**base, "section": c.section, "start": c.start, "end": c.end,
                     "path": ev["media"], "url": ev["url"], "text": c.text} for c in clips]
    else:
        doc_title, chunks = chunk_markdown(raw.decode("utf-8"), doc_title=ev["title"])
        # the README is the log of all sessions
        title = "Lecture notes" if ev["path"] == "repo/README.md" else doc_title
        texts = [c.text for c in chunks]
        payloads = [{**base, "title": title, "section": c.section,
                     "session_date": c.session_date or base["session_date"],
                     "url": f"{ev['url']}#{c.anchor}" if c.anchor else ev["url"], "text": c.text}
                    for c in chunks]

    vectors = rc.embed(texts) if texts else []
    return [PointStruct(id=str(uuid.uuid5(POINT_NAMESPACE, f"{source_id}:{checksum}:{i}")),
                        vector=vector, payload={**payload, "chunk_index": i})
            for i, (payload, vector) in enumerate(zip(payloads, vectors))]


def upsert(ctx: dict, ev: dict) -> str:
    client, collection = ctx["qdrant"], ctx["collection"]
    path = SOURCES_DIR / ev["path"]
    if not path.is_file():
        raise Stale(f"{ev['path']} is gone")
    raw = path.read_bytes()
    checksum = hashlib.sha256(raw).hexdigest()
    if checksum != ev["checksum"]:
        raise Stale(f"{ev['path']} changed since the event")
    if ev["kind"] == "transcript" and not (SOURCES_DIR / ev["media"]).is_file():
        raise Stale(f"{ev['media']} was removed meanwhile")
    current = indexed(client, collection, ev["source_id"])
    if current and current.get("checksum") == checksum and current.get("meta") == meta_hash(ev):
        return "unchanged"

    points = build_points(ev, raw, checksum)
    if not points and current is None:
        # nothing stored before either, e.g. a deck that is only drawings
        log.info("no text    %s", ev["source_id"])
        return "unchanged"
    if points:
        client.upsert(collection, points=points, wait=True)
    # delete the old version only once the new one is in
    client.delete(collection, wait=True, points_selector=FilterSelector(filter=Filter(
        must=[FieldCondition(key="source_id", match=MatchValue(value=ev["source_id"]))],
        must_not=[Filter(must=[
            FieldCondition(key="checksum", match=MatchValue(value=checksum)),
            FieldCondition(key="meta", match=MatchValue(value=meta_hash(ev))),
        ])],
    )))
    CHUNKS_WRITTEN.labels(ev["kind"]).inc(len(points))
    log.info("indexed    %s (%d chunks)", ev["source_id"], len(points))
    return "indexed" if points else "empty"


def delete(ctx: dict, source_id: str) -> str:
    client, collection = ctx["qdrant"], ctx["collection"]
    if indexed(client, collection, source_id) is None:
        return "absent"
    client.delete(collection, wait=True, points_selector=FilterSelector(filter=by_source(source_id)))
    log.info("removed    %s", source_id)
    return "deleted"


def reconcile(ctx: dict, ev: dict) -> str:
    keep = set(json.loads(ev["keep"]))
    stale = sorted(s for s in indexed_sources(ctx["qdrant"], ctx["collection"])
                   if s.startswith(ev["prefix"]) and s not in keep)
    for source_id in stale:
        with lock(ctx["redis"], source_id, wait=90):
            delete(ctx, source_id)
    return "deleted" if stale else "reconciled"


def process(ctx: dict, ev: dict) -> str:
    op = ev.get("op")
    if op == "reconcile":
        return reconcile(ctx, ev)
    if op not in ("upsert", "delete") or not ev.get("source_id"):
        raise ValueError(f"malformed event: {ev}")
    with lock(ctx["redis"], ev["source_id"], wait=90):
        return upsert(ctx, ev) if op == "upsert" else delete(ctx, ev["source_id"])


def bump_corpus_version(r: redis.Redis, outcome: str) -> None:
    if outcome not in ("indexed", "empty", "deleted"):
        return
    try:
        log.info("corpus version %s", r.incr(rc.CORPUS_VERSION_KEY))
    except redis.RedisError as exc:  # cached answers may be stale until their TTL
        log.error("Could not bump the corpus version: %s", exc)


def main() -> int:
    rc.setup_logging()
    start_http_server(rc.METRICS_PORT)
    collection = rc.collection_name()
    while True:
        try:
            r = redis.Redis.from_url(rc.REDIS_URL, decode_responses=True, socket_timeout=10)
            qdrant = QdrantClient(url=rc.QDRANT_URL, timeout=60)
            ensure_collection(qdrant, collection)
            r.setnx(rc.CORPUS_VERSION_KEY, 1)
            break
        except TRANSIENT as exc:
            log.warning("Waiting for Redis, Qdrant and Model Runner: %s", exc)
            time.sleep(5)

    ctx = {"redis": r, "qdrant": qdrant, "collection": collection}
    worker = StreamWorker(r, rc.INGEST_STREAM, rc.INGEST_GROUP, lambda ev: process(ctx, ev),
                          TRANSIENT, on_outcome=lambda outcome: bump_corpus_version(r, outcome))

    def stop(*_):
        worker.stopping = True  # finish the current event, then exit
    signal.signal(signal.SIGTERM, stop)
    worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
