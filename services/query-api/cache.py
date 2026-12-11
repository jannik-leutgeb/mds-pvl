"""Semantic cache in Redis.

Compares the question's embedding with earlier questions (Redis vector search).
If one is close enough, its answer is reused without retrieval or LLM call.
Only entries from the same chat model, embedding model and corpus version
match, and they expire after a TTL. If Redis is down, the cache is skipped for
a while.
"""

import hashlib
import json
import logging
import time
import uuid
from array import array
from dataclasses import dataclass

import redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query

log = logging.getLogger("cache")


@dataclass
class CacheHit:
    question: str
    answer: str
    sources: list[dict]
    similarity: float


class CacheUnavailable(Exception):
    pass


class SemanticCache:
    def __init__(self, url: str, version_key: str, threshold: float, ttl: int,
                 enabled: bool = True, retry_after: float = 30.0):
        self.redis = redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=1)
        self.version_key = version_key
        self.threshold = threshold
        self.ttl = ttl
        self.enabled = enabled
        self.retry_after = retry_after
        self._down_until = 0.0
        self._indexes: set[str] = set()

    def _call(self, fn, *args, **kwargs):
        # After a Redis error, skip the cache for retry_after seconds.
        if time.monotonic() < self._down_until:
            raise CacheUnavailable("cache bypassed after a recent Redis failure")
        try:
            return fn(*args, **kwargs)
        except redis.RedisError as exc:
            self._down_until = time.monotonic() + self.retry_after
            log.warning("Redis unavailable, bypassing the cache for %.0fs: %s",
                        self.retry_after, exc)
            raise CacheUnavailable(str(exc)) from exc

    @staticmethod
    def _tag(value: str) -> str:
        # hashed, so ':' '.' '-' need no escaping in TAG queries
        return hashlib.sha1(value.encode()).hexdigest()[:16]

    def _index(self, dim: int) -> str:
        """One index per vector dimension, created on first use."""
        name = f"idx:rag_cache:{dim}"
        if name in self._indexes:
            return name
        try:
            self.redis.ft(name).info()
        except redis.ResponseError:
            self.redis.ft(name).create_index(
                [
                    TagField("model"),
                    TagField("corpus"),
                    TextField("question"),
                    NumericField("created"),
                    VectorField("embedding", "HNSW",
                                {"TYPE": "FLOAT32", "DIM": dim, "DISTANCE_METRIC": "COSINE"}),
                ],
                definition=IndexDefinition(prefix=[f"rag:cache:{dim}:"], index_type=IndexType.HASH),
            )
            log.info("Created cache index %s", name)
        self._indexes.add(name)
        return name

    @staticmethod
    def _index_missing(exc: redis.ResponseError) -> bool:
        msg = str(exc).lower()
        return any(s in msg for s in ("index not found", "no such index", "unknown index"))

    def _search(self, dim: int, query: Query, params: dict):
        """Recreates the index once if it was dropped or Redis was reset."""
        def run():
            index = self._index(dim)
            try:
                return self.redis.ft(index).search(query, query_params=params)
            except redis.ResponseError as exc:
                if not self._index_missing(exc):
                    raise
                self._indexes.discard(index)
                return self.redis.ft(self._index(dim)).search(query, query_params=params)
        return self._call(run)

    def corpus_version(self) -> str:
        value = self._call(self.redis.get, self.version_key)
        return value.decode() if value else "0"

    def entries(self) -> int:
        total = 0
        for name in self._call(self.redis.execute_command, "FT._LIST"):
            name = name.decode() if isinstance(name, bytes) else name
            if name.startswith("idx:rag_cache:"):
                total += int(self._call(self.redis.ft(name).info)["num_docs"])
        return total

    def lookup(self, vector: list[float], model: str, corpus: str) -> tuple[CacheHit | None, float | None]:
        """Returns (hit or None, similarity of the closest entry)."""
        query = (
            Query(f"(@model:{{{self._tag(model)}}} @corpus:{{{self._tag(corpus)}}})"
                  "=>[KNN 1 @embedding $vec AS distance]")
            .sort_by("distance")
            .return_fields("question", "answer", "sources", "distance")
            .dialect(2)
        )
        result = self._search(len(vector), query, {"vec": array("f", vector).tobytes()})
        if not result.docs:
            return None, None
        doc = result.docs[0]
        similarity = 1.0 - float(doc.distance)  # cosine distance -> similarity
        if similarity < self.threshold:
            return None, similarity
        return CacheHit(question=doc.question, answer=doc.answer,
                        sources=json.loads(doc.sources), similarity=similarity), similarity

    def store(self, vector: list[float], model: str, corpus: str, question: str,
              answer: str, sources: list[dict]) -> None:
        index_prefix = f"rag:cache:{len(vector)}:"
        self._call(self._index, len(vector))
        key = index_prefix + uuid.uuid4().hex
        self._call(self.redis.hset, key, mapping={
            "model": self._tag(model),
            "corpus": self._tag(corpus),
            "question": question,
            "answer": answer,
            "sources": json.dumps(sources),
            "created": int(time.time()),
            "embedding": array("f", vector).tobytes(),
        })
        self._call(self.redis.expire, key, self.ttl)
