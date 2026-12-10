"""Worker that reads change events from the rag:ingest stream and updates Qdrant.

Replicas share the stream through a consumer group. Events can arrive twice, so
everything here must be safe to repeat: indexed checksums are skipped, and an
event is only acked once it is done. Events of a dead worker are claimed by
another one after CLAIM_IDLE_MS.
"""

import hashlib
import json
import logging
import signal
import socket
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import redis
import requests
from prometheus_client import Counter, Gauge, Histogram, start_http_server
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
from slides import chunk_pdf

log = logging.getLogger("embedder")

SOURCES_DIR = Path(rc.env("SOURCES_DIR", "/sources"))
CONSUMER = rc.env("CONSUMER_NAME", socket.gethostname())
CLAIM_IDLE_MS = int(rc.env("CLAIM_IDLE_MS", "60000"))   # pending this long, then another worker takes over
MAX_ATTEMPTS = int(rc.env("MAX_ATTEMPTS", "3"))
# The lock is renewed while the job runs, so it only expires if the worker died.
LOCK_TTL = 30
LOCK_WAIT = 90
POINT_NAMESPACE = uuid.UUID("7b0c6f3e-2f7a-4f0e-9a51-6f1d2c3b4a59")
TRANSIENT = (requests.ConnectionError, requests.Timeout, redis.ConnectionError,
             redis.TimeoutError, redis.exceptions.LockError, ResponseHandlingException,
             httpx.TransportError)

JOBS = Counter("ingest_jobs_total", "Processed ingestion events", ["op", "outcome"])
JOB_SECONDS = Histogram("ingest_job_seconds", "Time per ingestion event", ["kind"],
                        buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300))
CHUNKS_WRITTEN = Counter("ingest_chunks_written_total", "Chunks embedded and written", ["kind"])

stopping = False


class Stale(Exception):
    """The file on disk changed again since the event, a newer event follows."""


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
    return hashlib.sha256(json.dumps(rc.meta(ev), sort_keys=True).encode()).hexdigest()[:16]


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
    current = indexed(client, collection, ev["source_id"])
    if current and current.get("checksum") == checksum and current.get("meta") == meta_hash(ev):
        return "unchanged"

    points = build_points(ev, raw, checksum)
    if not points and current is None:
        # nothing stored before either, e.g. a deck that is only images
        log.info("no text    %s", label(ev))
        return "unchanged"
    if points:
        client.upsert(collection, points=points, wait=True)
    # delete the old version only once the new one is in
    client.delete(collection, wait=True, points_selector=FilterSelector(filter=Filter(
        must=[FieldCondition(key="source_id", match=MatchValue(value=ev["source_id"]))],
        must_not=[FieldCondition(key="checksum", match=MatchValue(value=checksum))],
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


@contextmanager
def lock(ctx: dict, source_id: str):
    """Keeps two workers from writing the same source at once."""
    held = ctx["redis"].lock(f"rag:lock:{source_id}", timeout=LOCK_TTL, blocking_timeout=LOCK_WAIT)
    if not held.acquire():
        raise redis.exceptions.LockError(f"{source_id} is locked by another worker")
    done = threading.Event()

    def renew():
        while not done.wait(LOCK_TTL / 3):
            try:
                held.reacquire()  # reset the TTL
            except redis.RedisError:
                return

    threading.Thread(target=renew, daemon=True).start()
    try:
        yield
    finally:
        done.set()
        try:
            held.release()
        except redis.exceptions.LockError:
            pass  # expired meanwhile


def reconcile(ctx: dict, ev: dict) -> str:
    keep = set(json.loads(ev["keep"]))
    stale = sorted(s for s in indexed_sources(ctx["qdrant"], ctx["collection"])
                   if s.startswith(ev["prefix"]) and s not in keep)
    for source_id in stale:
        with lock(ctx, source_id):
            delete(ctx, source_id)
    return "deleted" if stale else "reconciled"


def process(ctx: dict, ev: dict) -> str:
    op = ev.get("op")
    if op == "reconcile":
        return reconcile(ctx, ev)
    if op not in ("upsert", "delete") or not ev.get("source_id"):
        raise ValueError(f"malformed event: {ev}")
    with lock(ctx, ev["source_id"]):
        return upsert(ctx, ev) if op == "upsert" else delete(ctx, ev["source_id"])


def bump_corpus_version(r: redis.Redis) -> None:
    try:
        log.info("corpus version %s", r.incr(rc.CORPUS_VERSION_KEY))
    except redis.RedisError as exc:  # cached answers may be stale until their TTL
        log.error("Could not bump the corpus version: %s", exc)


def delivery_count(r: redis.Redis, msg_id: str) -> int:
    pending = r.xpending_range(rc.INGEST_STREAM, rc.INGEST_GROUP, min=msg_id, max=msg_id, count=1)
    return pending[0]["times_delivered"] if pending else 1


def label(ev: dict) -> str:
    return ev.get("source_id") or ev.get("prefix") or "?"


def handle(ctx: dict, msg_id: str, ev: dict) -> None:
    r, op = ctx["redis"], ev.get("op", "?")
    started = time.perf_counter()
    try:
        outcome = process(ctx, ev)
    except Stale as exc:
        outcome = "stale"
        log.info("stale      %s: %s", label(ev), exc)
    except TRANSIENT as exc:
        # Ollama, Qdrant or Redis down: leave it pending and retry later. An outage
        # must not count against MAX_ATTEMPTS.
        JOBS.labels(op, "retry").inc()
        log.warning("retry      %s %s later: %s", op, label(ev), exc)
        time.sleep(5)
        return
    except Exception as exc:
        attempts = delivery_count(r, msg_id)
        if attempts < MAX_ATTEMPTS:
            JOBS.labels(op, "failed").inc()
            log.error("failed     %s %s (attempt %d/%d): %s", op, label(ev),
                      attempts, MAX_ATTEMPTS, exc)
            return
        r.xadd(rc.DEAD_LETTER_STREAM, {**ev, "error": str(exc)[:500], "attempts": attempts,
                                       "message_id": msg_id}, maxlen=1000, approximate=True)
        r.xack(rc.INGEST_STREAM, rc.INGEST_GROUP, msg_id)
        JOBS.labels(op, "dead").inc()
        log.error("dead       %s %s after %d attempts: %s", op, label(ev), attempts, exc)
        return

    r.xack(rc.INGEST_STREAM, rc.INGEST_GROUP, msg_id)
    JOBS.labels(op, outcome).inc()
    JOB_SECONDS.labels(ev.get("kind") or op).observe(time.perf_counter() - started)
    if outcome in ("indexed", "empty", "deleted"):
        bump_corpus_version(r)


def ensure_group(r: redis.Redis) -> None:
    try:
        r.xgroup_create(rc.INGEST_STREAM, rc.INGEST_GROUP, id="0", mkstream=True)
        log.info("Created consumer group %s on %s", rc.INGEST_GROUP, rc.INGEST_STREAM)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def register_stream_gauges(r: redis.Redis) -> None:
    """Backlog of the consumer group. Acked entries stay in the stream, so its
    length says nothing; lag and pending do."""
    def group_field(name: str):
        def read() -> float:
            try:
                for group in r.xinfo_groups(rc.INGEST_STREAM):
                    if group["name"] == rc.INGEST_GROUP:
                        return float(group.get(name) or 0)
            except redis.RedisError:
                pass
            return float("nan")
        return read

    def dead_letters() -> float:
        try:
            return float(r.xlen(rc.DEAD_LETTER_STREAM))
        except redis.RedisError:
            return float("nan")

    Gauge("ingest_stream_lag", "Events not yet delivered to any worker").set_function(group_field("lag"))
    Gauge("ingest_stream_pending", "Events delivered but not acknowledged").set_function(
        group_field("pending"))
    Gauge("ingest_dead_letters", "Events in the dead-letter stream").set_function(dead_letters)


def prune_consumers(r: redis.Redis) -> None:
    """Removes consumers of old containers. Only idle ones without pending
    events, otherwise those events would be lost."""
    for consumer in r.xinfo_consumers(rc.INGEST_STREAM, rc.INGEST_GROUP):
        if (consumer["name"] != CONSUMER and consumer["pending"] == 0
                and consumer["idle"] > max(10 * CLAIM_IDLE_MS, 3_600_000)):
            r.xgroup_delconsumer(rc.INGEST_STREAM, rc.INGEST_GROUP, consumer["name"])
            log.info("Removed idle consumer %s", consumer["name"])


def run(ctx: dict) -> None:
    r = ctx["redis"]
    ensure_group(r)
    # after a restart, first finish what this consumer had already taken
    own = r.xreadgroup(rc.INGEST_GROUP, CONSUMER, {rc.INGEST_STREAM: "0"}, count=100)
    for msg_id, ev in (own[0][1] if own else []):
        if ev:
            handle(ctx, msg_id, ev)

    log.info("Worker %s waiting for events on %s", CONSUMER, rc.INGEST_STREAM)
    next_prune = 0.0
    while not stopping:
        if time.monotonic() > next_prune:
            prune_consumers(r)
            next_prune = time.monotonic() + 300
        # events of dead workers and failed ones
        _, claimed, _ = r.xautoclaim(rc.INGEST_STREAM, rc.INGEST_GROUP, CONSUMER,
                                     min_idle_time=CLAIM_IDLE_MS, start_id="0-0", count=10)
        entries = [(msg_id, ev) for msg_id, ev in claimed if ev]
        if not entries:
            fresh = r.xreadgroup(rc.INGEST_GROUP, CONSUMER, {rc.INGEST_STREAM: ">"},
                                 count=1, block=5000)
            entries = fresh[0][1] if fresh else []
        for msg_id, ev in entries:
            handle(ctx, msg_id, ev)


def main() -> int:
    rc.setup_logging()

    def stop(*_):
        global stopping
        stopping = True  # finish the current event, then exit
    signal.signal(signal.SIGTERM, stop)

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
            log.warning("Waiting for Redis, Qdrant and Ollama: %s", exc)
            time.sleep(5)
    register_stream_gauges(r)
    ctx = {"redis": r, "qdrant": qdrant, "collection": collection}

    while not stopping:
        try:
            run(ctx)
        except TRANSIENT as exc:
            log.warning("Connection problem, retrying: %s", exc)
            time.sleep(5)
    log.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
