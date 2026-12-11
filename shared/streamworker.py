"""Consumer-group worker loop shared by the embedder and the transcriber.

Events are acked only when done. A worker's pending events are claimed by
another one after CLAIM_IDLE_MS, unless its heartbeat keeps them fresh: a long
job of a live worker is never taken over, the job of a dead one is.
"""

import logging
import socket
import threading
import time
from contextlib import contextmanager
from typing import Callable

import redis
from prometheus_client import Counter, Gauge, Histogram

import ragcommon as rc

log = logging.getLogger("worker")

CONSUMER = rc.env("CONSUMER_NAME", socket.gethostname())
CLAIM_IDLE_MS = int(rc.env("CLAIM_IDLE_MS", "60000"))   # pending this long, then another worker takes over
MAX_ATTEMPTS = int(rc.env("MAX_ATTEMPTS", "3"))
# The lock is renewed while the job runs, so it only expires if the worker died.
LOCK_TTL = 30

JOBS = Counter("ingest_jobs_total", "Processed events", ["op", "outcome"])
JOB_SECONDS = Histogram("ingest_job_seconds", "Time per event", ["kind"],
                        buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300, 900, 1800, 3600))


class Stale(Exception):
    """The file on disk changed again since the event, a newer event follows."""


class Busy(Exception):
    """Another worker is on the same source; try again later."""


@contextmanager
def renewing(interval: float, renew: Callable[[], None]):
    """Calls renew every interval seconds while the block runs."""
    done = threading.Event()

    def loop():
        while not done.wait(interval):
            try:
                renew()
            except redis.RedisError:
                return

    threading.Thread(target=loop, daemon=True).start()
    try:
        yield
    finally:
        done.set()


@contextmanager
def lock(r: redis.Redis, source_id: str, wait: float):
    """Keeps two workers from working on the same source at once."""
    # not thread-local, so the renewing thread can use the token
    held = r.lock(f"rag:lock:{source_id}", timeout=LOCK_TTL, blocking_timeout=wait, thread_local=False)
    if not held.acquire():
        raise Busy(f"{source_id} is locked by another worker")
    try:
        with renewing(LOCK_TTL / 3, held.reacquire):
            yield
    finally:
        try:
            held.release()
        except redis.exceptions.LockError:
            pass  # expired meanwhile


class StreamWorker:
    def __init__(self, r: redis.Redis, stream: str, group: str,
                 process: Callable[[dict], str], transient: tuple[type[Exception], ...],
                 on_outcome: Callable[[str], None] = lambda outcome: None):
        self.r, self.stream, self.group = r, stream, group
        self.process, self.transient, self.on_outcome = process, transient, on_outcome
        self.stopping = False

    def heartbeat(self, msg_id: str) -> None:
        # resets the idle time without counting as another delivery
        self.r.xclaim(self.stream, self.group, CONSUMER, min_idle_time=0,
                      message_ids=[msg_id], justid=True)

    def delivery_count(self, msg_id: str) -> int:
        pending = self.r.xpending_range(self.stream, self.group, min=msg_id, max=msg_id, count=1)
        return pending[0]["times_delivered"] if pending else 1

    def handle(self, msg_id: str, ev: dict) -> None:
        op, label = ev.get("op", "?"), ev.get("source_id") or ev.get("prefix") or "?"
        started = time.perf_counter()
        try:
            with renewing(CLAIM_IDLE_MS / 3000, lambda: self.heartbeat(msg_id)):
                outcome = self.process(ev)
        except Stale as exc:
            outcome = "stale"
            log.info("stale      %s: %s", label, exc)
        except (Busy, *self.transient) as exc:
            # a dependency is down or the source is busy: retry later, without
            # counting against MAX_ATTEMPTS
            JOBS.labels(op, "retry").inc()
            log.warning("retry      %s %s later: %s", op, label, exc)
            time.sleep(5)
            return
        except Exception as exc:
            attempts = self.delivery_count(msg_id)
            if attempts < MAX_ATTEMPTS:
                JOBS.labels(op, "failed").inc()
                log.error("failed     %s %s (attempt %d/%d): %s", op, label, attempts, MAX_ATTEMPTS, exc)
                return
            self.r.xadd(rc.DEAD_LETTER_STREAM, {**ev, "stream": self.stream, "error": str(exc)[:500],
                                                "attempts": attempts, "message_id": msg_id},
                        maxlen=1000, approximate=True)
            self.r.xack(self.stream, self.group, msg_id)
            JOBS.labels(op, "dead").inc()
            log.error("dead       %s %s after %d attempts: %s", op, label, attempts, exc)
            return

        self.r.xack(self.stream, self.group, msg_id)
        JOBS.labels(op, outcome).inc()
        JOB_SECONDS.labels(ev.get("kind") or op).observe(time.perf_counter() - started)
        self.on_outcome(outcome)

    def ensure_group(self) -> None:
        try:
            self.r.xgroup_create(self.stream, self.group, id="0", mkstream=True)
            log.info("Created consumer group %s on %s", self.group, self.stream)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def register_gauges(self) -> None:
        """Backlog of the consumer group. Acked entries stay in the stream, so its
        length says nothing; lag and pending do."""
        def group_field(name: str):
            def read() -> float:
                try:
                    for group in self.r.xinfo_groups(self.stream):
                        if group["name"] == self.group:
                            return float(group.get(name) or 0)
                except redis.RedisError:
                    pass
                return float("nan")
            return read

        def dead_letters() -> float:
            try:
                return float(self.r.xlen(rc.DEAD_LETTER_STREAM))
            except redis.RedisError:
                return float("nan")

        Gauge("ingest_stream_lag", "Events not yet delivered to any worker").set_function(group_field("lag"))
        Gauge("ingest_stream_pending", "Events delivered but not acknowledged").set_function(
            group_field("pending"))
        Gauge("ingest_dead_letters", "Events in the dead-letter stream").set_function(dead_letters)

    def prune_consumers(self) -> None:
        """Removes consumers of old containers. Only idle ones without pending
        events, otherwise those events would be lost."""
        for consumer in self.r.xinfo_consumers(self.stream, self.group):
            if (consumer["name"] != CONSUMER and consumer["pending"] == 0
                    and consumer["idle"] > max(10 * CLAIM_IDLE_MS, 3_600_000)):
                self.r.xgroup_delconsumer(self.stream, self.group, consumer["name"])
                log.info("Removed idle consumer %s", consumer["name"])

    def run_once(self) -> None:
        self.ensure_group()
        # after a restart, first finish what this consumer had already taken
        own = self.r.xreadgroup(self.group, CONSUMER, {self.stream: "0"}, count=100)
        for msg_id, ev in (own[0][1] if own else []):
            if ev:
                self.handle(msg_id, ev)

        log.info("Worker %s waiting for events on %s", CONSUMER, self.stream)
        next_prune = 0.0
        while not self.stopping:
            if time.monotonic() > next_prune:
                self.prune_consumers()
                next_prune = time.monotonic() + 300
            # events of dead workers and failed ones
            _, claimed, _ = self.r.xautoclaim(self.stream, self.group, CONSUMER,
                                              min_idle_time=CLAIM_IDLE_MS, start_id="0-0", count=1)
            entries = [(msg_id, ev) for msg_id, ev in claimed if ev]
            if not entries:
                fresh = self.r.xreadgroup(self.group, CONSUMER, {self.stream: ">"}, count=1, block=5000)
                entries = fresh[0][1] if fresh else []
            for msg_id, ev in entries:
                self.handle(msg_id, ev)

    def run(self) -> None:
        self.register_gauges()
        while not self.stopping:
            try:
                self.run_once()
            except self.transient as exc:
                log.warning("Connection problem, retrying: %s", exc)
                time.sleep(5)
        log.info("Stopped")
