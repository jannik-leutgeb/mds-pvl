# Lecture RAG

Ask questions about the content of the *Modern Distributed Systems* lecture and get answers that cite their sources: the section of the lecture notes or tutorial, the slide, opened at the right page, or the recording, at the right second. Everything runs locally with Docker Compose. PVL project.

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

On a fresh start, the chat UI comes up once the index has content, which takes a few minutes. If a port is taken, change it in `.env`.

### Slides

The slides come from the lecture's Google Drive folder. There are two ways to get them in:

- **Without an API key** (default): download the PDFs from the [Drive folder](https://drive.google.com/drive/folders/1XDFBGt3_kw2rOLEt2ncjO4XFYBhNZnhD) and put them into `./drive` (or the folder set in `DRIVE_PATH`). The fetcher picks up new, changed and removed files on its next sync, or right away with `POST /sync` (see [Try it](#try-it)).
- **With an API key:** set `GDRIVE_API_KEY` in `.env`, and the fetcher syncs the Drive folder on its own. `./drive` is then not used.

To get an API key (free, no billing account needed):

1. Open the [Google Cloud console](https://console.cloud.google.com) and create a project.
2. Under *APIs & Services → Library*, enable the **Google Drive API**.
3. Under *APIs & Services → Credentials*, choose *Create credentials → API key* and copy the key.
4. Optionally, edit the key and restrict it to the Google Drive API.
5. Put it into `.env` as `GDRIVE_API_KEY` and restart the fetcher:

```bash
docker compose up -d fetcher
```

The folder is public, so no OAuth is needed.

### Recordings

The recordings are off by default: several GB of video and hours of transcription on the CPU. To index them, set this in `.env`:

```dotenv
FETCH_VIDEO=true
```

They then come from the same place as the slides: the Drive folder with an API key, otherwise the MP4 files in `./drive`. The `transcriber` turns each one into text with timestamps ([faster-whisper](https://github.com/SYSTRAN/faster-whisper), model `small.en`) and runs in the background while the chat already works. On an M3 (8 cores, 1.7 GB of RAM for the transcriber) it runs at about 3× realtime, so a 90-minute lecture takes about half an hour. `WHISPER_MODEL=base.en` is about three times faster, but less accurate. Each recording is transcribed once; the transcript is kept, and a restart doesn't redo it. When a recording is deleted or replaced, the fetcher removes its old transcript.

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

Ask in the chat at <http://localhost:8085>, or from the command line. With the recordings indexed, a citation like "Recap and cloud native landscape – 2:31–3:33" opens the video at 2:31.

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

Ingestion runs in the background and can be poked at.

Sync now instead of waiting for `SYNC_INTERVAL` (15 min):

```bash
curl -X POST localhost:8000/sync
```

See the backlog, workers, dead letters and the last sync per source:

```bash
curl -s localhost:8000/status | jq .ingestion
```

Stop the worker and sync. The events wait in the stream:

```bash
docker compose stop embedder
```

```bash
curl -X POST localhost:8000/sync
```

Start it again, and the backlog drains:

```bash
docker compose start embedder
```

Scale out. Prometheus finds every replica on its own:

```bash
docker compose up -d --scale embedder=3 embedder
```

Kill the worker holding a job, and another one takes it over after `CLAIM_IDLE_MS`. This shows which consumer holds which event:

```bash
docker compose exec redis redis-cli XPENDING rag:ingest embedders - + 10
```

Then kill that consumer's container:

```bash
docker kill <container of that consumer>
```

Events that failed for good:

```bash
docker compose exec redis redis-cli XRANGE rag:ingest:dead - +
```

With two transcribers, a running transcription is not taken over by the idle one, however long it takes. Its worker sends a heartbeat:

```bash
docker compose up -d --scale transcriber=2 transcriber
```

The Grafana dashboard shows all of this live: requests, cache hits, latency per step, stream lag, worker jobs and transcription speed.

## Configuration

Everything is set in `.env`; [.env.example](.env.example) lists all options with their defaults.

- **Chat model.** `LLM_MODEL` is the default. The model picker in the chat lists every chat model installed in Ollama, so a model added with `ollama pull` shows up within a minute. `LLM_MODELS` fixes the list instead.
- **Where the models run:** see [above](#where-the-models-run).
- **Sources.** `REPO_URL`, `REPO_BRANCH` and `REPO_INCLUDE` (which files of the repo), `GDRIVE_FOLDER_ID`, `GDRIVE_API_KEY` and `DRIVE_PATH` (see [Slides](#slides)), `SYNC_INTERVAL` in seconds, `FETCH_VIDEO` for the [recordings](#recordings).
- **Workers.** `CLAIM_IDLE_MS` (60000) is how long a job may run before another worker takes it over, so keep it above the longest job. `MAX_ATTEMPTS` (3) is how often a failing event is retried before it goes to the dead-letter stream.
- **Transcription.** `WHISPER_MODEL` (`small.en`), `WHISPER_COMPUTE_TYPE` (`float32`, about twice as fast as `int8` on ARM CPUs), `WHISPER_THREADS` (all cores).
- **Cache.** `CACHE_ENABLED` (true), `CACHE_THRESHOLD` (0.90), `CACHE_TTL` in seconds (86400), `REDIS_MAXMEMORY` (256mb). To empty the cache:

  ```bash
  docker compose exec redis redis-cli FT.DROPINDEX idx:rag_cache:768 DD
  ```

- **Keep-alive.** Ollama unloads a model after 5 minutes, and reloading it costs seconds. The embedding model is kept for `EMBED_KEEP_ALIVE` (30m). For the chat model in a native Ollama, run this and restart the Ollama app:

  ```bash
  launchctl setenv OLLAMA_KEEP_ALIVE 30m
  ```

## Data and secrets

- Secrets (the Grafana password, API keys) are only in `.env`, which is git-ignored.
- The Drive API key only goes to the fetcher, in a request header, never in a URL or log line.
- Nothing from the lecture material is in this repo. Files in `./drive` are git-ignored; the services only mount the folder read-only. Everything the fetcher downloads (repo, Drive PDFs and videos) and the transcripts go into the `sources` volume.
- The query API serves the slides and recordings on localhost, so that citations can open the right page or second.
- Chat history is in the `chat-ui-data` volume, cached answers in `redis-data`, metrics in `prometheus-data` (kept 15 days), the Whisper model in `whisper-models`.
- This deletes all of it, including the index and, with the Ollama container, the models:

  ```bash
  docker compose down -v
  ```

## Architecture

```mermaid
flowchart LR
  GH[GitHub<br/>maeddes/hft-26-winter] -->|git fetch| F[fetcher]
  GD[Google Drive<br/>or ./drive] -->|Drive API v3<br/>or folder| F
  F --> V[(volume: sources)]
  F -->|one event per change| S[[Redis Stream<br/>rag:ingest]]
  F -->|videos| TS[[Redis Stream<br/>rag:transcribe]]
  TS -->|consumer group| T[transcriber × N]
  V --> T
  T -->|transcript| V
  T -->|transcript event| S
  S -->|consumer group| E[embedder × N]
  V --> E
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
  P -->|scrape| F & E & T & QD
  G[Grafana :3000] --> P
```

| Service | What it does |
|---|---|
| `frontend` | Open WebUI, no login, talks only to the query API |
| `query-api` | Answers questions (FastAPI). Speaks the OpenAI chat completions API to the UI and to the LLM, plus `/ask`, `/sync`, `/status` and `/files` for slides and videos |
| `fetcher` | Mirrors the repo and the Drive files into the `sources` volume (or watches `./drive`) and publishes one event per changed file |
| `transcriber` | Scalable worker: turns recordings into transcripts with timestamps |
| `embedder` | Scalable worker: chunks, embeds and writes to Qdrant |
| `qdrant` | Vector store |
| `redis` | Event streams, semantic cache, corpus version and locks |
| `model-init` | Pulls missing models through Ollama's API, then exits |
| `ollama` | Only with `COMPOSE_PROFILES=ollama` |
| `prometheus`, `grafana` | Metrics and the dashboard |

Compose starts things in order with `depends_on` conditions: models, then Redis and Qdrant, then fetcher and embedder. The query API only reports healthy once the index has content, and the chat UI waits for that.

The query API offers each chat model of the LLM endpoint as its own model, `lecture-rag/<model>`, so the model picker in any OpenAI-compatible chat UI chooses which LLM answers. Follow-up questions work: retrieval uses the previous question too. Open WebUI's own background features (titles, tags, follow-up suggestions, its own RAG, web search) are off, since each would trigger another slow LLM call.

### Ingestion

The fetcher only detects changes; the workers do the expensive part. Videos take a detour: the transcribers turn them into transcripts, which then go to the embedders like any other file, under the video's source ID. They are decoupled by a Redis Stream, so either side can be down, slow or scaled without the other noticing.

```mermaid
sequenceDiagram
  participant F as fetcher
  participant S as Redis Stream rag:ingest
  participant E1 as embedder 1
  participant E2 as embedder 2
  participant Q as Qdrant
  F->>F: sync repo + Drive, compare with manifest
  F->>S: XADD upsert / delete / reconcile
  S->>E1: XREADGROUP (consumer group "embedders")
  E1->>Q: chunk, embed, upsert, delete old version
  E1->>S: XACK (only after success)
  Note over E1: crashes mid-job → event stays pending
  E2->>S: XAUTOCLAIM after CLAIM_IDLE_MS
  E2->>Q: same work again (idempotent)
```

Delivery is at-least-once, so every step has to be safe to repeat:

- A worker acknowledges an event only after it is done. If it dies, another worker claims the event after `CLAIM_IDLE_MS`.
- Chunk IDs are derived from the file's checksum, and files that are already indexed are skipped. The new version of a file is written before the old one is deleted.
- The fetcher publishes events before saving its manifest, so a crash in between only means duplicate events.
- On startup, the fetcher publishes every file once, plus a reconcile event per source. That rebuilds a wiped index and removes files that disappeared.
- A source that can't be listed (network down, no API key) is skipped, never treated as empty.
- A per-source lock in Redis (30 s, renewed while the job runs) keeps two workers off the same file. The lock of a killed worker just expires.
- While a worker runs a job, a heartbeat (`XCLAIM … JUSTID` on its own event) keeps the event from looking idle. So a 90-minute transcription is never taken over by another worker, but the job of a killed worker is, after `CLAIM_IDLE_MS`.
- If Ollama, Qdrant or Redis are unreachable, the event is retried indefinitely. Other errors are retried `MAX_ATTEMPTS` times, then the event goes to `rag:ingest:dead`.

**Chunking.** Markdown is split by heading and linked to the GitHub anchor. PDFs become one chunk per slide, cited as "Slide 12: …" and linked to that page of the PDF (Drive's viewer can't open a given page). Repeated slides like the agenda are indexed once. Four of the eight decks are mostly images and contribute little, since there is no OCR. Transcripts become windows of 60 s that overlap by 15 s, linked to the start of the window in the video.

### Semantic cache

Many students ask the same question in different words. The question gets embedded for retrieval anyway, so the query API first looks for a similar earlier question in Redis (vector search, cosine). If one is close enough, its answer comes back right away, without retrieval or LLM: about 0.1 s instead of 15–20 s.

- A cached answer only counts for the same chat model, embedding model and corpus version. The embedder bumps the version on every index change, so new material invalidates old answers. Entries also expire after `CACHE_TTL`.
- Only the first question of a chat is cached. Follow-ups depend on the conversation.
- The threshold of 0.90 is measured. With `embeddinggemma:300m`, different questions on the same topic score up to 0.86 ("scale a stateful service" vs. "… a stateless service"), so 0.90 keeps a margin. Close rewordings score 0.91–0.99 and hit; looser ones score lower and go the normal way. The value depends on the embedding model, so measure again after changing it.
- The sources block in the chat marks a cached answer and shows the similarity.
- If Redis is down, the cache is skipped for 30 s at a time. Answers get slower, not wrong.

### Metrics

The query API exposes metrics at `/metrics`, the fetcher and every worker on port 9100. Qdrant is scraped too.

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
| `fetch_runs_total{source, status}`, `fetch_changes_total{source, change}` | Sync runs and changed files |
| `fetch_last_success_timestamp_seconds{source}`, `fetch_files{source}` | Freshness and size of each source |
| `ingest_jobs_total{op, outcome}`, `ingest_job_seconds{kind}` | Worker jobs and their duration |
| `ingest_stream_lag`, `ingest_stream_pending`, `ingest_dead_letters` | Backlog of each consumer group (label `job`) |
| `transcribe_audio_seconds_total`, `transcribe_busy_seconds_total` | Audio transcribed and time spent; their ratio is the speed |

## Versions

All images and models are pinned, no `latest` tags: `ollama/ollama:0.40.21`, `qdrant/qdrant:v1.20.3`, `ghcr.io/open-webui/open-webui:v0.14.0`, `redis:8.12.1`, `prom/prometheus:v3.16.0`, `grafana/grafana:13.3.2`, `python:3.14.10-slim-trixie`, `embeddinggemma:300m`, `qwen3:4b-instruct-2507-q4_K_M`, Whisper `small.en` at a fixed Hugging Face revision. Python packages are pinned in each service's `requirements.txt`.
