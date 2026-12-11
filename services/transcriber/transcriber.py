"""Worker that transcribes recordings from the rag:transcribe stream with faster-whisper.

A transcript is stored per video checksum and model, so a video is transcribed
only once, however often its event arrives. The transcript then goes to the
embedders as a normal rag:ingest event under the video's source_id.
"""

import hashlib
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import redis
from prometheus_client import Counter, start_http_server

import ragcommon as rc
from streamworker import Stale, StreamWorker, lock

log = logging.getLogger("transcriber")

SOURCES_DIR = Path(rc.env("SOURCES_DIR", "/sources"))
TRANSCRIPTS_DIR = SOURCES_DIR / "transcripts"
MODEL = rc.env("WHISPER_MODEL", "small.en")
# pinned, so a rebuild can't silently change the transcripts
REVISIONS = {"small.en": "d1d751a5f8271d482d14ca55d9e2deeebbae577f"}
REVISION = rc.env("WHISPER_REVISION", "") or REVISIONS.get(MODEL)
# float32 is about twice as fast as int8 on ARM CPUs
COMPUTE_TYPE = rc.env("WHISPER_COMPUTE_TYPE", "float32")
THREADS = int(rc.env("WHISPER_THREADS", "0")) or os.cpu_count() or 4
BEAM_SIZE = int(rc.env("WHISPER_BEAM_SIZE", "1"))
TRANSIENT = (redis.ConnectionError, redis.TimeoutError, redis.exceptions.LockError)

AUDIO_SECONDS = Counter("transcribe_audio_seconds_total", "Seconds of audio transcribed")
BUSY_SECONDS = Counter("transcribe_busy_seconds_total", "Seconds spent transcribing")

_model = None


class ModelUnavailable(Exception):
    """The model could not be loaded or downloaded; not the event's fault."""


def model():
    global _model
    if _model is None:
        try:
            from faster_whisper import WhisperModel
            from faster_whisper.utils import download_model
            path = download_model(MODEL, cache_dir="/models", revision=REVISION)
            _model = WhisperModel(path, device="cpu", compute_type=COMPUTE_TYPE, cpu_threads=THREADS)
        except Exception as exc:
            raise ModelUnavailable(f"{MODEL}: {exc}") from exc
        log.info("Loaded whisper %s (%s, %d threads)", MODEL, COMPUTE_TYPE, THREADS)
    return _model


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def transcribe(video: Path, target: Path, label: str) -> None:
    started = time.perf_counter()
    # the VAD filter skips silence, where Whisper tends to repeat itself
    segments, info = model().transcribe(str(video), language="en", vad_filter=True, beam_size=BEAM_SIZE)
    out, next_report = [], 300
    for s in segments:
        out.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
        if s.end > next_report:
            log.info("progress   %s %d of %d min", label, s.end // 60, info.duration // 60)
            next_report += 300
    elapsed = time.perf_counter() - started
    AUDIO_SECONDS.inc(info.duration)
    BUSY_SECONDS.inc(elapsed)
    log.info("transcribed %s: %d min in %d min (%.1fx realtime)",
             label, info.duration // 60, elapsed // 60, info.duration / elapsed)
    tmp = target.with_suffix(".part")
    tmp.write_text(json.dumps({"model": MODEL, "revision": REVISION, "duration": info.duration,
                               "segments": out}))
    tmp.replace(target)  # atomic


def process(r: redis.Redis, ev: dict) -> str:
    if ev.get("op") != "upsert" or ev.get("kind") != "video":
        raise ValueError(f"unexpected event: {ev}")
    video = SOURCES_DIR / ev["path"]
    if not video.is_file():
        raise Stale(f"{ev['path']} is gone")
    if sha256(video) != ev["checksum"]:
        raise Stale(f"{ev['path']} changed since the event")

    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    target = TRANSCRIPTS_DIR / f"{ev['checksum'][:16]}-{MODEL}.json"
    outcome = "cached"
    if not target.is_file():
        # own key: the embedder may work on the same source meanwhile
        with lock(r, f"transcribe:{ev['source_id']}", wait=5):
            if not target.is_file():
                transcribe(video, target, ev["source_id"])
                outcome = "transcribed"

    r.xadd(rc.INGEST_STREAM, {
        "op": "upsert", "source_id": ev["source_id"], "kind": "transcript",
        "path": target.relative_to(SOURCES_DIR).as_posix(), "checksum": sha256(target),
        "media": ev["path"], "title": ev["title"], "url": ev.get("url", ""),
        "source_type": "recording", "session_date": ev.get("session_date", ""),
    }, maxlen=10000, approximate=True)
    return outcome


def main() -> int:
    rc.setup_logging()
    start_http_server(rc.METRICS_PORT)
    r = redis.Redis.from_url(rc.REDIS_URL, decode_responses=True, socket_timeout=10)
    worker = StreamWorker(r, rc.TRANSCRIBE_STREAM, rc.TRANSCRIBE_GROUP, lambda ev: process(r, ev),
                          (*TRANSIENT, ModelUnavailable))

    def stop(*_):
        worker.stopping = True  # Docker kills it after 10 s, a running job is then redone
    signal.signal(signal.SIGTERM, stop)
    worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
