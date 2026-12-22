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


MODEL_RUNNER_URL = "http://model-runner.docker.internal/engines/v1"


def openai_base(url: str) -> str:
    """Docker Model Runner's OpenAI-compatible API lives under /engines/v1."""
    url = url.rstrip("/")
    return url if url.endswith("/v1") else f"{url}/engines/v1"


# Set by Compose from the top-level models element
EMBED_URL = openai_base(env("EMBED_URL", MODEL_RUNNER_URL))
EMBED_MODEL = env("EMBED_MODEL", "ai/qwen3-embedding:4b-q4_K_M")
QDRANT_URL = env("QDRANT_URL", "http://qdrant:6333")
EMBED_BATCH_SIZE = int(env("EMBED_BATCH_SIZE", "16"))
REDIS_URL = env("REDIS_URL", "redis://redis:6379/0")
# Bumped on every index change. Part of the cache key, so it invalidates old answers.
CORPUS_VERSION_KEY = "rag:corpus_version"

# Ingestion: one event per changed file, consumed by the embedder group
INGEST_STREAM = "rag:ingest"
DEAD_LETTER_STREAM = "rag:ingest:dead"
INGEST_GROUP = "embedders"
# Videos go to the transcribers first, their transcripts then to rag:ingest
TRANSCRIBE_STREAM = "rag:transcribe"
TRANSCRIBE_GROUP = "transcribers"
FETCH_TRIGGER_KEY = "rag:fetch:trigger"   # LPUSH to sync now
FETCH_STATUS_KEY = "rag:fetch:status"     # last sync per source
# A change to any of those metadata fields, e.g. a file renamed in Drive, means
# re-indexing even if the content is the same.
META_FIELDS = ("kind", "path", "title", "source_type", "session_date", "url")


def meta(entry: dict) -> dict:
    return {k: entry.get(k) or None for k in META_FIELDS}
METRICS_PORT = int(env("METRICS_PORT", "9100"))

# Most embedding models want a prefix on queries, some also on documents.
# (query, document) per model family, from each model card.
QUERY_INSTRUCTION = (
    "Given a student's question about a university course on distributed systems, "
    "retrieve passages from the course material that answer the question"
)
SEARCH = "Represent this sentence for searching relevant passages: "
PREFIXES = {
    "embeddinggemma": ("task: search result | query: ", "title: none | text: "),
    "qwen3-embedding": (f"Instruct: {QUERY_INSTRUCTION}\nQuery: ", ""),
    "nomic-embed-text": ("search_query: ", "search_document: "),
    "snowflake-arctic-embed": (SEARCH, ""),
    "snowflake-arctic-embed2": ("query: ", ""),
    "mxbai-embed-large": (SEARCH, ""),
    "bge-large": (SEARCH, ""),
}
# ai/qwen3-embedding:4b-q4_K_M -> qwen3-embedding
MODEL_FAMILY = EMBED_MODEL.rsplit("/", 1)[-1].split(":")[0].lower()
QUERY_PREFIX, DOCUMENT_PREFIX = PREFIXES.get(MODEL_FAMILY, ("", ""))


def collection_name(model: str = EMBED_MODEL) -> str:
    return "chunks_" + re.sub(r"[^a-zA-Z0-9]+", "_", model).strip("_").lower()


def embed(texts: list[str], *, is_query: bool = False) -> list[list[float]]:
    prefix = QUERY_PREFIX if is_query else DOCUMENT_PREFIX
    texts = [prefix + t for t in texts]
    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[start : start + EMBED_BATCH_SIZE]
        response = requests.post(
            f"{EMBED_URL}/embeddings", json={"model": EMBED_MODEL, "input": batch}, timeout=600)
        response.raise_for_status()
        data = sorted(response.json()["data"], key=lambda d: d["index"])
        vectors.extend(d["embedding"] for d in data)
    return vectors


def warm_up() -> None:
    """Loads the embedding model so the first question isn't slow."""
    try:
        embed(["warm-up"])
        log.info("Embedding model %s loaded", EMBED_MODEL)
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
