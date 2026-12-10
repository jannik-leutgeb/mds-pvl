"""Shared by the embedder and the query API.

Both must use the same embedding model, so the collection name contains the
model name: changing EMBED_MODEL starts a new collection.
"""

import logging
import os
import re

import requests

log = logging.getLogger(__name__)


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing required environment variable {name}")
    return value


OLLAMA_URL = env("OLLAMA_URL", "http://ollama:11434").rstrip("/")
EMBED_MODEL = env("EMBED_MODEL", "qwen3-embedding:0.6b")
QDRANT_URL = env("QDRANT_URL", "http://qdrant:6333")
EMBED_BATCH_SIZE = int(env("EMBED_BATCH_SIZE", "16"))
REDIS_URL = env("REDIS_URL", "redis://redis:6379/0")
# Bumped on every index change. Part of the cache key, so it invalidates old answers.
CORPUS_VERSION_KEY = "rag:corpus_version"

# Ingestion: one event per changed file, consumed by the embedder group
INGEST_STREAM = "rag:ingest"
DEAD_LETTER_STREAM = "rag:ingest:dead"
INGEST_GROUP = "embedders"
FETCH_TRIGGER_KEY = "rag:fetch:trigger"   # LPUSH to sync now
FETCH_STATUS_KEY = "rag:fetch:status"     # last sync per source
# A change to any of those metadata fields, e.g. a file renamed in Drive, means
# re-indexing even if the content is the same.
META_FIELDS = ("kind", "path", "title", "source_type", "session_date", "url")


def meta(entry: dict) -> dict:
    return {k: entry.get(k) or None for k in META_FIELDS}
METRICS_PORT = int(env("METRICS_PORT", "9100"))
# Ollama unloads models after 5 minutes by default, reloading takes seconds
EMBED_KEEP_ALIVE = env("EMBED_KEEP_ALIVE", "30m")

# Qwen3-Embedding wants an instruction on queries, not on documents
QUERY_INSTRUCTION = (
    "Given a student's question about a university course on distributed systems, "
    "retrieve passages from the course material that answer the question"
)


def collection_name(model: str = EMBED_MODEL) -> str:
    return "chunks_" + re.sub(r"[^a-zA-Z0-9]+", "_", model).strip("_").lower()


def embed(texts: list[str], *, is_query: bool = False) -> list[list[float]]:
    if is_query:
        texts = [f"Instruct: {QUERY_INSTRUCTION}\nQuery: {t}" for t in texts]
    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[start : start + EMBED_BATCH_SIZE]
        response = requests.post(
            f"{OLLAMA_URL}/api/embed",
            json={"model": EMBED_MODEL, "input": batch, "keep_alive": EMBED_KEEP_ALIVE},
            timeout=600,
        )
        response.raise_for_status()
        vectors.extend(response.json()["embeddings"])
    return vectors


def warm_up() -> None:
    """Loads the embedding model so the first question isn't slow."""
    try:
        embed(["warm-up"])
        log.info("Embedding model %s loaded (keep_alive %s)", EMBED_MODEL, EMBED_KEEP_ALIVE)
    except requests.RequestException as exc:
        log.warning("Warm-up of %s failed: %s", EMBED_MODEL, exc)


def setup_logging() -> None:
    logging.basicConfig(
        level=env("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # these log every single request at INFO
    for noisy in ("httpx", "httpx2", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
