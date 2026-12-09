# Lecture RAG

Ask questions about the content of the *Modern Distributed Systems* lecture and get answers that cite their sources: the section of the lecture notes or tutorial they came from. Everything runs locally with Docker Compose. PVL project.

## Run

You need Docker with Compose. By default, Ollama runs in a container too, and Docker needs about 8 GB of memory. With Ollama installed on the machine itself, the stack needs only about 2 GB and answers much faster. The chat model can also be a cloud model from any provider with an OpenAI-compatible API (see [below](#where-the-models-run)).

The first start downloads Open WebUI (several GB) and about 3 GB of models, so it takes a while.

Copy the example settings, then set `GRAFANA_ADMIN_PASSWORD` in `.env`:

```bash
cp .env.example .env
```

Start the stack:

```bash
docker compose up --build
```

Then open:

| | |
|---|---|
| Chat | <http://localhost:8085> |
| Grafana dashboard | <http://localhost:3000> (no login needed to view) |
| Query API docs | <http://localhost:8000/docs> |
| Prometheus | <http://localhost:9090> |
| Qdrant | <http://localhost:6333/dashboard> |

On a fresh start, the chat UI comes up once the index is built, which takes a few minutes. If a port is taken, change it in `.env`.

### Where the models run

- **Ollama in a container** (default): self-contained, but CPU only on macOS, so an answer takes 70–90 s on an M3.
- **Ollama on the machine** ([ollama.com](https://ollama.com)): uses the GPU, an answer takes 10–20 s, and Docker needs far less memory. Remove `COMPOSE_PROFILES` from `.env` and set:

  ```dotenv
  OLLAMA_URL=http://host.docker.internal:11434
  LLM_BASE_URL=http://host.docker.internal:11434/v1
  ```

- **Cloud chat model:** any provider with an OpenAI-compatible API, no code changes. Embeddings still run on Ollama, either way above. The retrieved lecture passages are sent to the provider.

  ```dotenv
  LLM_BASE_URL=https://<provider>/v1
  LLM_MODEL=<model>
  LLM_API_KEY=<secret>
  ```

Missing Ollama models are pulled automatically.

## Try it

Ask in the chat at <http://localhost:8085>, or from the command line:

```bash
curl -s localhost:8000/ask -H 'Content-Type: application/json' \
  -d '{"question": "Why does state inside the instances prevent scaling?"}' | jq
```

`/ask` returns the answer with its sources, timings and the cache result. Ask the same thing in other words and the answer comes from the semantic cache in about 0.1 s.

The same through the OpenAI-compatible API that the chat UI uses:

```bash
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model": "lecture-rag/qwen3:4b-instruct-2507-q4_K_M", "messages": [{"role": "user", "content": "Explain the CAP theorem."}]}' \
  | jq -r '.choices[0].message.content'
```

After the lecture repo changed, fetch it again:

```bash
docker compose run --rm fetcher
```

Then index it. Unchanged files are skipped:

```bash
docker compose run --rm embedder
```

The Grafana dashboard shows all of this live: requests, cache hits and latency per step.

## Configuration

Everything is set in `.env`; [.env.example](.env.example) lists all options with their defaults.

- **Chat model.** `LLM_MODEL` is the default. The model picker in the chat lists every chat model installed in Ollama, so a model added with `ollama pull` shows up within a minute. `LLM_MODELS` fixes the list instead.
- **Where the models run:** see [above](#where-the-models-run).
- **Sources.** `REPO_URL`, `REPO_BRANCH` and `REPO_INCLUDE` (which files of the repo).
- **Cache.** `CACHE_ENABLED` (true), `CACHE_THRESHOLD` (0.96), `CACHE_TTL` in seconds (86400), `REDIS_MAXMEMORY` (256mb). To empty the cache:

  ```bash
  docker compose exec redis redis-cli FT.DROPINDEX idx:rag_cache:1024 DD
  ```

- **Keep-alive.** Ollama unloads a model after 5 minutes, and reloading it costs seconds. The embedding model is kept for `EMBED_KEEP_ALIVE` (30m). For the chat model in a native Ollama, run this and restart the Ollama app:

  ```bash
  launchctl setenv OLLAMA_KEEP_ALIVE 30m
  ```

## Data and secrets

- Secrets (the Grafana password, a cloud API key) are only in `.env`, which is git-ignored.
- Nothing from the lecture material is in this repo. The fetcher downloads it into the `sources` volume.
- Chat history is in the `chat-ui-data` volume, cached answers in `redis-data`, metrics in `prometheus-data` (kept 15 days).
- This deletes all of it, including the index and, with the Ollama container, the models:

  ```bash
  docker compose down -v
  ```

## Architecture

```mermaid
flowchart LR
  GH[GitHub<br/>maeddes/hft-26-winter] -->|git clone / fetch| F[fetcher]
  F --> V[(volume: sources)]
  V --> E[embedder]
  E -->|embed| OL[(Ollama<br/>container or native)]
  E -->|upsert| QD[(Qdrant)]
  U[Browser] --> FE[Open WebUI :8085]
  FE -->|OpenAI-compatible API<br/>models lecture-rag/*| Q[query-api :8000]
  Q -->|embed question| OL
  Q -->|top-k| QD
  Q -->|OpenAI-compatible<br/>chat completions| LLM{{Ollama or cloud LLM}}
  Q <-->|semantic cache<br/>vector search| R[(Redis)]
  E -->|bump corpus version| R
  P[Prometheus :9090] -->|scrape /metrics| Q
  P -->|scrape| QD
  G[Grafana :3000] --> P
```

| Service | What it does |
|---|---|
| `frontend` | Open WebUI, no login, talks only to the query API |
| `query-api` | Answers questions (FastAPI). Speaks the OpenAI chat completions API to the UI and to the LLM, plus `/ask` and `/status` |
| `fetcher` | Clones or updates the course repo in the `sources` volume, then exits |
| `embedder` | Chunks, embeds and writes to Qdrant, then exits |
| `qdrant` | Vector store |
| `redis` | Semantic cache and corpus version |
| `model-init` | Pulls missing models through Ollama's API, then exits |
| `ollama` | Only with `COMPOSE_PROFILES=ollama` |
| `prometheus`, `grafana` | Metrics and the dashboard |

Compose starts things in order with `depends_on` conditions: models and the repo first, then Redis and Qdrant, then the embedder. The query API starts once indexing is done and only reports healthy if the index has content. The chat UI waits for that.

The query API offers each chat model of the LLM endpoint as its own model, `lecture-rag/<model>`, so the model picker in any OpenAI-compatible chat UI chooses which LLM answers. Follow-up questions work: retrieval uses the previous question too. Open WebUI's own background features (titles, tags, follow-up suggestions, its own RAG, web search) are off, since each would trigger another slow LLM call.

### Indexing

The fetcher clones or updates the repo; then the embedder indexes it. Running both again is safe:

- Files whose checksum is already indexed are skipped.
- For a changed file, the new chunks are written before the old ones are deleted, so a question never finds the file missing.
- Files that left the repo are removed from the index.
- If anything changed, the embedder bumps the corpus version in Redis, which invalidates cached answers.

Markdown is split by heading, and each chunk links to its GitHub anchor.

### Semantic cache

Many students ask the same question in different words. The question gets embedded for retrieval anyway, so the query API first looks for a similar earlier question in Redis (vector search, cosine). If one is close enough, its answer comes back right away, without retrieval or LLM: about 0.1 s instead of 15–20 s.

- A cached answer only counts for the same chat model and corpus version. The embedder bumps the version on every index change, so new material invalidates old answers. Entries also expire after `CACHE_TTL`.
- Only the first question of a chat is cached. Follow-ups depend on the conversation.
- The threshold of 0.96 is measured. With `qwen3-embedding:0.6b`, paraphrases score 0.98–0.99, but different questions on the same topic score up to 0.94 ("scale a stateful service" vs. "… a stateless service": 0.937). A lower threshold would return wrong answers.
- The sources block in the chat marks a cached answer and shows the similarity.
- If Redis is down, the cache is skipped for 30 s at a time. Answers get slower, not wrong.

### Metrics

The query API exposes metrics at `/metrics`. Qdrant is scraped too.

| Metric | Meaning |
|---|---|
| `rag_requests_total{endpoint, cache, model}` | Answered questions; `cache` is `hit`, `miss`, `skip` (follow-up), `disabled` or `error` |
| `rag_request_seconds{cache}` | Time per answer |
| `rag_stage_seconds{stage}` | Time for `embed`, `cache` and `retrieve` |
| `rag_generate_seconds{model}` | LLM time per answer |
| `rag_cache_similarity` | Similarity of the closest cached question, for tuning the threshold |
| `rag_retrieval_top_score` | Score of the best chunk; low values hint at questions the material doesn't cover |
| `rag_llm_errors_total{model}` | Failed LLM calls |
| `rag_cache_entries`, `rag_index_chunks`, `rag_corpus_version` | State of cache and index |

## Versions

All images and models are pinned, no `latest` tags: `ollama/ollama:0.40.21`, `qdrant/qdrant:v1.20.3`, `ghcr.io/open-webui/open-webui:v0.14.0`, `redis:8.12.1`, `prom/prometheus:v3.16.0`, `grafana/grafana:13.3.2`, `python:3.14.10-slim-trixie`, `qwen3-embedding:0.6b`, `qwen3:4b-instruct-2507-q4_K_M`. Python packages are pinned in each service's `requirements.txt`.
