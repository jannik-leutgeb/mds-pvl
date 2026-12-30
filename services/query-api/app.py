"""Query API: answers questions about the lecture.

Per question: embed it, check the semantic cache, retrieve chunks from Qdrant,
let the LLM answer from them and cache the answer.

It speaks the OpenAI chat completions API both ways: it calls the LLM through
it and offers it to the chat UI, as one model lecture-rag/<model> per chat
model of the LLM endpoint. Cited sources are appended to each answer.
"""

import json
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlparse

import redis
import requests
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI, OpenAIError
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field
from qdrant_client import QdrantClient

import ragcommon as rc
from cache import CacheHit, CacheUnavailable, SemanticCache

rc.setup_logging()
log = logging.getLogger("query-api")

# Empty: the local chat model that Compose starts in Docker Model Runner
LLM_BASE_URL = rc.openai_base(rc.env("LLM_BASE_URL", "") or rc.env("LOCAL_LLM_URL", rc.MODEL_RUNNER_URL))
LLM_MODEL = rc.env("LLM_MODEL", "") or rc.env("LOCAL_LLM_MODEL", "ai/qwen3:4b-instruct-2507-q4_K_M")
LLM_API_KEY = rc.env("LLM_API_KEY", "") or "unused"  # Model Runner ignores it, but the client needs one
LLM_TIMEOUT = float(rc.env("LLM_TIMEOUT", "180"))
LLM_TEMPERATURE = float(rc.env("LLM_TEMPERATURE", "0.2"))
TOP_K = int(rc.env("TOP_K", "6"))
HISTORY_MESSAGES = int(rc.env("HISTORY_MESSAGES", "6"))
PUBLIC_MODEL_ID = rc.env("PUBLIC_MODEL_ID", "lecture-rag")
# empty: offer all chat models of the endpoint
LLM_MODELS = [m.strip() for m in rc.env("LLM_MODELS", "").split(",") if m.strip()]
LLM_MODEL_EXCLUDE = re.compile(rc.env(
    "LLM_MODEL_EXCLUDE", r"embed|rerank|whisper|tts|transcribe|moderation|dall-e|image"), re.I)
MODEL_LIST_TTL = float(rc.env("MODEL_LIST_TTL", "60"))

COLLECTION = rc.collection_name()
# where the browser reaches this API, for the slide links
PUBLIC_URL = rc.env("PUBLIC_URL", "http://localhost:8000").rstrip("/")
DRIVE_DIR = Path(rc.env("SOURCES_DIR", "/sources")) / "drive"
LOCAL_DIR = Path(rc.env("SOURCES_DIR", "/sources")) / "local"   # DRIVE_PATH without an API key
SOURCES_MARKER = "\n\n---\n**Sources**"
RELATED_MARKER = "\n\n---\n**Related material**"
SYSTEM_PROMPT = """\
You are a teaching assistant for the university course "Modern Distributed Systems".
Answer the student's latest question using only the numbered passages from the course material.
Earlier messages are context for follow-up questions; the passages are your only source of facts.
Rules:
- Cite the passages you use with their number in square brackets, e.g. [2] or [1][3].
- Answer only the latest question. Do not repeat what earlier answers in the conversation already said.
- Start directly with the answer. Place each citation right after the statement it supports, never at the beginning of the answer.
- Do not add a list of sources at the end; it is added automatically.
- If the passages do not answer the question, say that the course material does not cover it. Do not guess.
- Be concise: a short paragraph or a few bullet points. Answer in English."""


@asynccontextmanager
async def lifespan(_: FastAPI):
    # warm up in the background, startup doesn't wait for it
    threading.Thread(target=rc.warm_up, daemon=True).start()
    yield


app = FastAPI(title="Lecture RAG – query API", version="0.4.0", lifespan=lifespan)
# the sync button in Grafana calls this API from the browser
app.add_middleware(CORSMiddleware, allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
                   allow_methods=["POST"], allow_headers=["*"])
qdrant = QdrantClient(url=rc.QDRANT_URL, timeout=10)
llm = OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY, timeout=LLM_TIMEOUT, max_retries=1)
cache = SemanticCache(
    url=rc.REDIS_URL,
    version_key=rc.CORPUS_VERSION_KEY,
    threshold=float(rc.env("CACHE_THRESHOLD", "0.93")),
    ttl=int(rc.env("CACHE_TTL", "86400")),
    enabled=rc.env("CACHE_ENABLED", "true").lower() == "true",
)


# Metrics

LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 45, 60, 90, 120, 180)
REQUESTS = Counter("rag_requests_total", "Answered questions",
                   ["endpoint", "cache", "model"])  # cache: hit|miss|skip|disabled|error
REQUEST_SECONDS = Histogram("rag_request_seconds", "Time to answer a question (server side)",
                            ["cache"], buckets=LATENCY_BUCKETS)
STAGE_SECONDS = Histogram("rag_stage_seconds", "Time per pipeline stage",
                          ["stage"], buckets=LATENCY_BUCKETS)  # embed|cache|retrieve
GENERATE_SECONDS = Histogram("rag_generate_seconds", "Time the LLM needs for an answer",
                             ["model"], buckets=LATENCY_BUCKETS)
CACHE_SIMILARITY = Histogram(
    "rag_cache_similarity", "Similarity of the closest cached question (hit or not)",
    buckets=(0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.88, 0.9, 0.92, 0.94, 0.96, 0.98, 0.99, 1.0))
RETRIEVAL_TOP_SCORE = Histogram(
    "rag_retrieval_top_score", "Similarity of the best retrieved chunk",
    buckets=(0.3, 0.4, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.9, 1.0))
LLM_ERRORS = Counter("rag_llm_errors_total", "Failed LLM calls", ["model"])
ERRORS = Counter("rag_errors_total", "Questions that failed before the LLM", ["stage"])  # embed|retrieve
CACHE_THRESHOLD_GAUGE = Gauge("rag_cache_threshold", "Configured similarity threshold for a hit")
CACHE_THRESHOLD_GAUGE.set(cache.threshold)
# Start the common series at 0, otherwise rate() misses their first event.
for _state in ("hit", "miss", "skip", "disabled", "error"):
    REQUEST_SECONDS.labels(_state)
    for _endpoint in ("chat", "ask"):
        REQUESTS.labels(_endpoint, _state, LLM_MODEL)
for _stage in ("embed", "cache", "retrieve"):
    STAGE_SECONDS.labels(_stage)
GENERATE_SECONDS.labels(LLM_MODEL)
LLM_ERRORS.labels(LLM_MODEL)
for _stage in ("embed", "retrieve"):
    ERRORS.labels(_stage)


def _safe(fn):
    def wrapped() -> float:
        try:
            return float(fn())
        except Exception:
            return math.nan
    return wrapped


Gauge("rag_corpus_version", "Current corpus version").set_function(_safe(cache.corpus_version))
Gauge("rag_cache_entries", "Answers in the semantic cache").set_function(_safe(cache.entries))
Gauge("rag_index_chunks", "Chunks in the vector store").set_function(
    _safe(lambda: qdrant.count(COLLECTION, exact=False).count))


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Chat models

_model_cache: tuple[float, list[str]] = (0.0, [])


def discover_models() -> list[str]:
    """Chat models of the LLM endpoint, embedding models etc. left out by name."""
    # Model Runner lists docker.io/ai/..., but takes ai/... like everywhere else
    ids = {m.id.removeprefix("docker.io/") for m in llm.models.list()}
    return sorted(i for i in ids if not LLM_MODEL_EXCLUDE.search(i))


def available_models() -> list[str]:
    """Default model first. Cached, and never empty."""
    global _model_cache
    if LLM_MODELS:
        models = LLM_MODELS
    elif time.monotonic() - _model_cache[0] < MODEL_LIST_TTL:
        models = _model_cache[1]
    else:
        try:
            models = discover_models()
        except Exception as exc:  # endpoint down: still offer the default model
            log.warning("Could not list models at %s: %s", LLM_BASE_URL, exc)
            models = []
        _model_cache = (time.monotonic(), models)
    return [LLM_MODEL] + [m for m in models if m != LLM_MODEL]


def resolve_model(requested: str | None) -> str:
    """lecture-rag/<model> -> <model>"""
    if not requested or requested == PUBLIC_MODEL_ID:
        return LLM_MODEL
    return requested.removeprefix(f"{PUBLIC_MODEL_ID}/")


# Pipeline: embed, cache, retrieve

@dataclass
class Prepared:
    vector: list[float]
    cache_state: str                 # hit | miss | skip | disabled | error
    cached: CacheHit | None = None
    similarity: float | None = None  # closest cached question, hit or not
    corpus: str | None = None
    hits: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)
    started: float = field(default_factory=time.perf_counter)


def timed(timings: dict, stage: str, fn, *args, **kwargs):
    t = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        timings[stage] = time.perf_counter() - t
        if stage != "generate":  # has its own metric, by model
            STAGE_SECONDS.labels(stage).observe(timings[stage])


def prepare(query: str, model: str, top_k: int, cacheable: bool) -> Prepared:
    timings: dict = {}
    started = time.perf_counter()
    try:
        vector = timed(timings, "embed", rc.embed, [query], is_query=True)[0]
    except requests.RequestException as exc:
        ERRORS.labels("embed").inc()
        log.error("Embedding failed: %s", exc)
        raise HTTPException(503, "Embedding service unavailable") from exc

    p = Prepared(vector=vector, cache_state="disabled", timings=timings, started=started)
    if cache.enabled and not cacheable:
        p.cache_state = "skip"   # follow-ups depend on the conversation
    elif cache.enabled:
        try:
            # a new embedding model never meets answers cached with the old one
            p.corpus = f"{rc.EMBED_MODEL}:{cache.corpus_version()}"
            hit, similarity = timed(timings, "cache", cache.lookup, vector, model, p.corpus)
            p.similarity = similarity
            if similarity is not None:
                CACHE_SIMILARITY.observe(similarity)
            if hit:
                p.cache_state, p.cached = "hit", hit
                return p
            p.cache_state = "miss"
        except CacheUnavailable:
            p.cache_state = "error"

    try:
        p.hits = timed(timings, "retrieve", lambda: qdrant.query_points(
            COLLECTION, query=vector, limit=top_k, with_payload=True).points)
    except Exception as exc:
        ERRORS.labels("retrieve").inc()
        log.error("Retrieval failed: %s", exc)
        raise HTTPException(503, "Vector store unavailable") from exc
    if p.hits:
        RETRIEVAL_TOP_SCORE.observe(p.hits[0].score)
    return p


def finish(p: Prepared, endpoint: str, model: str, question: str, answer: str,
           sources: list[dict], llm_failed: bool = False) -> None:
    """Records metrics and caches a fresh answer."""
    if p.cache_state == "miss" and answer and not llm_failed:
        try:
            cache.store(p.vector, model, p.corpus, question, answer, sources)
        except CacheUnavailable:
            pass
    total = time.perf_counter() - p.started
    REQUESTS.labels(endpoint, p.cache_state, model).inc()
    REQUEST_SECONDS.labels(p.cache_state).observe(total)
    if "generate" in p.timings:
        GENERATE_SECONDS.labels(model).observe(p.timings["generate"])
    similarity = f" (similarity {p.cached.similarity:.3f})" if p.cached else ""
    log.info("%s %s: cache %s%s, %.2fs total (%s), cited %s", endpoint, model, p.cache_state,
             similarity, total, ", ".join(f"{k} {v:.2f}" for k, v in p.timings.items()),
             sorted(cited_numbers(answer)))


# Prompt and sources

def build_context(hits) -> str:
    blocks = []
    for n, hit in enumerate(hits, 1):
        p = hit.payload
        blocks.append(f"[{n}] Source: {p['title']} – {p['section']}\n{p['text']}")
    return "\n\n---\n\n".join(blocks)


def build_messages(history: list[dict], question: str, hits) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        *history,
        {"role": "user", "content": f"Passages:\n\n{build_context(hits)}\n\nQuestion: {question}"},
    ]


LEADING_CITATIONS = re.compile(r"^\s*(?:\[\d+\]\s*)+")


def clean_answer(text: str) -> str:
    # drop <think> blocks and citations the model put before the answer
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    return LEADING_CITATIONS.sub("", text).strip()


def cited_numbers(answer: str) -> set[int]:
    return {int(n) for n in re.findall(r"\[(\d+)\]", answer)}


def source_list(hits, answer: str) -> list[dict]:
    cited = cited_numbers(answer)
    return [
        {
            "n": n,
            "cited": n in cited,
            "score": round(hit.score, 4),
            "title": hit.payload["title"],
            "section": hit.payload["section"],
            "source_type": hit.payload["source_type"],
            "session_date": hit.payload.get("session_date"),
            "url": link(hit.payload),
        }
        for n, hit in enumerate(hits, 1)
    ]


def link(payload: dict) -> str:
    """Slides and recordings link to our own copy, opened at the cited page or
    second. Drive's viewer can do neither."""
    path = payload.get("path", "")
    if payload.get("page"):
        fragment = f"#page={payload['page']}"
    elif payload.get("start") is not None:
        fragment = f"#t={int(payload['start'])}"  # HTML media fragment
    else:
        return payload["url"]
    for prefix, route in (("drive/", "files"), ("local/", "local-files")):
        if path.startswith(prefix):
            return f"{PUBLIC_URL}/{route}/{quote(path.removeprefix(prefix))}{fragment}"
    return payload["url"]


def sources_markdown(sources: list[dict], cached: CacheHit | None = None) -> str:
    """The cited sources, or the three best matches if nothing was cited."""
    cited = [s for s in sources if s["cited"]]
    heading, shown = (SOURCES_MARKER, cited) if cited else (RELATED_MARKER, sources[:3])
    if cached:
        heading += f" · _cached answer (similarity {cached.similarity:.2f})_"
    lines = []
    for s in shown:
        meta = f" · {s['session_date']}" if s["session_date"] else ""
        label = f"{s['title']} – {s['section']}".replace("[", "(").replace("]", ")")
        lines.append(f"- **[{s['n']}]** [{label}]({s['url']}) · _{s['source_type']}{meta}_")
    return heading + "\n\n" + "\n".join(lines)


NO_MATERIAL = "No course material has been indexed yet."


# Health and status

@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Ready once the index has content. Redis is not needed: without it,
    answers are just slower."""
    try:
        if not qdrant.collection_exists(COLLECTION):
            return JSONResponse({"ready": False, "reason": "collection missing"}, status_code=503)
        count = qdrant.count(COLLECTION, exact=False).count
    except Exception as exc:  # Qdrant unreachable
        return JSONResponse({"ready": False, "reason": str(exc)}, status_code=503)
    if count == 0:
        return JSONResponse({"ready": False, "reason": "index empty"}, status_code=503)
    return {"ready": True, "chunks": count}


@app.get("/status")
def status():
    try:
        chunks = qdrant.count(COLLECTION, exact=True).count if qdrant.collection_exists(COLLECTION) else 0
    except Exception:
        chunks = None
    try:
        cache_info = {"enabled": cache.enabled, "threshold": cache.threshold,
                      "entries": cache.entries(), "corpus_version": cache.corpus_version()}
    except CacheUnavailable as exc:
        cache_info = {"enabled": cache.enabled, "error": str(exc)}
    return {
        "collection": COLLECTION,
        "chunks": chunks,
        "embed_model": rc.EMBED_MODEL,
        "llm_model": LLM_MODEL,
        "llm_models": available_models(),
        "llm_host": urlparse(LLM_BASE_URL).netloc,  # host only, never the key
        "cache": cache_info,
        "ingestion": ingestion_status(),
    }


def group_status(r: redis.Redis, stream: str, group_name: str) -> dict:
    try:
        groups = {g["name"].decode() if isinstance(g["name"], bytes) else g["name"]: g
                  for g in r.xinfo_groups(stream)}
    except redis.ResponseError:  # stream not created yet
        groups = {}
    group = groups.get(group_name, {})
    consumers = r.xinfo_consumers(stream, group_name) if group else []
    return {"lag": group.get("lag"), "pending": group.get("pending"),
            "workers": sum(1 for c in consumers if c["idle"] < 60_000)}


def ingestion_status() -> dict:
    try:
        r = cache.redis
        fetch = {k.decode(): json.loads(v) for k, v in r.hgetall(rc.FETCH_STATUS_KEY).items()}
        return {**group_status(r, rc.INGEST_STREAM, rc.INGEST_GROUP),
                "transcription": group_status(r, rc.TRANSCRIBE_STREAM, rc.TRANSCRIBE_GROUP),
                "dead_letters": r.xlen(rc.DEAD_LETTER_STREAM), "sources": fetch}
    except redis.RedisError as exc:
        return {"error": str(exc)}


@app.post("/sync", status_code=202)
def request_sync():
    """Asks the fetcher to sync now instead of waiting for SYNC_INTERVAL."""
    try:
        cache.redis.lpush(rc.FETCH_TRIGGER_KEY, int(time.time()))
    except redis.RedisError as exc:
        raise HTTPException(503, "Redis unavailable") from exc
    return {"requested": True}


# the downloaded slides, for the page links
app.mount("/files", StaticFiles(directory=DRIVE_DIR, check_dir=False), name="files")
app.mount("/local-files", StaticFiles(directory=LOCAL_DIR, check_dir=False), name="local-files")


# Plain JSON API, for scripts and tests

class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    model: str | None = None  # default: LLM_MODEL


@app.post("/ask")
def ask(req: AskRequest):
    question = req.question.strip()
    model = resolve_model(req.model)
    # A custom top_k changes the context, so such answers are not cached.
    p = prepare(question, model, req.top_k or TOP_K, cacheable=req.top_k is None)
    result = {"llm_model": model, "timings": p.timings,
              "cache": {"state": p.cache_state,
                        "similarity": round(p.similarity, 4) if p.similarity is not None else None}}

    if p.cached:
        finish(p, "ask", model, question, p.cached.answer, p.cached.sources)
        return {**result, "answer": p.cached.answer, "sources": p.cached.sources}
    if not p.hits:
        return {**result, "answer": NO_MATERIAL, "sources": []}

    try:
        completion = timed(p.timings, "generate", llm.chat.completions.create,
                           model=model, temperature=LLM_TEMPERATURE,
                           messages=build_messages([], question, p.hits))
    except OpenAIError as exc:
        LLM_ERRORS.labels(model).inc()
        log.error("LLM call failed: %s", exc)
        raise HTTPException(502, f"LLM backend error: {type(exc).__name__}") from exc

    answer = clean_answer(completion.choices[0].message.content)
    sources = source_list(p.hits, answer)
    finish(p, "ask", model, question, answer, sources)
    return {**result, "answer": answer, "sources": sources}


# OpenAI-compatible API for the chat UI

class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    stream: bool = False


def text_of(message: ChatMessage) -> str:
    """Content is a string or a list of parts; only text counts."""
    if isinstance(message.content, list):
        return "\n".join(p.get("text", "") for p in message.content
                         if isinstance(p, dict) and p.get("type") == "text")
    return message.content or ""


def split_conversation(messages: list[ChatMessage]) -> tuple[list[dict], str, str]:
    """Returns (history for the LLM, latest question, retrieval query)."""
    turns = [m for m in messages if m.role in ("user", "assistant")]
    if not turns or turns[-1].role != "user":
        raise HTTPException(400, "The last message must be from the user")
    question = text_of(turns[-1]).strip()
    if not question:
        raise HTTPException(400, "Empty question")

    history = []
    for m in turns[:-1][-HISTORY_MESSAGES:]:
        text = text_of(m)
        if m.role == "assistant":  # drop the sources block we appended
            text = text.split(SOURCES_MARKER)[0].split(RELATED_MARKER)[0]
        history.append({"role": m.role, "content": text.strip()})

    # a follow-up like "and why?" says little on its own, so search with the
    # previous question too
    previous = [text_of(m) for m in turns[:-1] if m.role == "user"]
    query = f"{previous[-1]}\n{question}" if previous else question
    return history, question, query


def public_id(model: str) -> str:
    return f"{PUBLIC_MODEL_ID}/{model}"


def completion_chunk(cid: str, created: int, model: str, delta: dict,
                     finish_reason: str | None = None) -> str:
    chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
             "model": public_id(model),
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
    return f"data: {json.dumps(chunk)}\n\n"


def completion_response(cid: str, created: int, model: str, content: str) -> dict:
    return {
        "id": cid, "object": "chat.completion", "created": created, "model": public_id(model),
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
    }


def single_message_stream(cid: str, created: int, model: str, content: str) -> StreamingResponse:
    def gen() -> Iterator[str]:
        yield completion_chunk(cid, created, model, {"role": "assistant", "content": content})
        yield completion_chunk(cid, created, model, {}, "stop")
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/v1/models")
def list_models():
    """Each chat model of the LLM endpoint, wrapped in the RAG pipeline."""
    return {"object": "list", "data": [
        {"id": public_id(m), "name": f"{m} · RAG", "object": "model", "created": 0,
         "owned_by": "lecture-rag"}
        for m in available_models()]}


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest):
    history, question, query = split_conversation(req.messages)
    model = resolve_model(req.model)
    p = prepare(query, model, TOP_K, cacheable=not history)
    cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())

    if p.cached or not p.hits:
        if p.cached:
            content = p.cached.answer + sources_markdown(p.cached.sources, p.cached)
            finish(p, "chat", model, question, p.cached.answer, p.cached.sources)
        else:
            content = NO_MATERIAL
        if req.stream:
            return single_message_stream(cid, created, model, content)
        return completion_response(cid, created, model, content)

    messages = build_messages(history, question, p.hits)

    if not req.stream:
        try:
            completion = timed(p.timings, "generate", llm.chat.completions.create,
                               model=model, temperature=LLM_TEMPERATURE, messages=messages)
        except OpenAIError as exc:
            LLM_ERRORS.labels(model).inc()
            log.error("LLM call failed: %s", exc)
            raise HTTPException(502, f"LLM backend error: {type(exc).__name__}") from exc
        answer = clean_answer(completion.choices[0].message.content)
        sources = source_list(p.hits, answer)
        finish(p, "chat", model, question, answer, sources)
        return completion_response(cid, created, model, answer + sources_markdown(sources))

    def stream() -> Iterator[str]:
        yield completion_chunk(cid, created, model, {"role": "assistant", "content": ""})
        t = time.perf_counter()
        answer, pending, failed = "", "", False  # hold back the start until it can't be a citation
        try:
            upstream = llm.chat.completions.create(
                model=model, temperature=LLM_TEMPERATURE, messages=messages, stream=True)
            for chunk in upstream:
                if not chunk.choices or not chunk.choices[0].delta.content:
                    continue
                piece = chunk.choices[0].delta.content
                if not answer and pending is not None:
                    pending += piece
                    stripped = LEADING_CITATIONS.sub("", pending)
                    if not stripped.strip() or re.fullmatch(r"\s*\[\d*", stripped):
                        continue  # still only citations (or an unfinished one)
                    piece, pending = stripped.lstrip(), None
                answer += piece
                yield completion_chunk(cid, created, model, {"content": piece})
        except OpenAIError as exc:
            failed = True
            LLM_ERRORS.labels(model).inc()
            log.error("LLM stream failed: %s", exc)
            yield completion_chunk(cid, created, model,
                                   {"content": f"\n\n_LLM backend error: {type(exc).__name__}_"})
        p.timings["generate"] = time.perf_counter() - t
        sources = source_list(p.hits, answer)
        finish(p, "chat", model, question, answer, sources, llm_failed=failed)
        yield completion_chunk(cid, created, model, {"content": sources_markdown(sources)})
        yield completion_chunk(cid, created, model, {}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
