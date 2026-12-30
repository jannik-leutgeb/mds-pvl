# Lecture RAG

Ask questions about the content of the *Modern Distributed Systems* lecture and get answers that cite their sources: the section of the lecture notes or tutorial, the slide, opened at the right page, or the recording, at the right second. Everything runs locally with Docker Compose. PVL project.

## What it demonstrates

Answering questions about documents has a slow side and a fast one. Reading, transcribing and embedding the material takes hours; a question should be answered in seconds. The project shows how to split the two into services that scale, fail and recover on their own:

| Pattern | Where | See it |
|---|---|---|
| Asynchronous messaging | The fetcher publishes changes to a Redis Stream, workers process them in the background | Stop the embedder: events wait, and it catches up after a restart |
| Horizontal scaling | Several workers share a stream through a consumer group | `--scale embedder=3` |
| Failure and recovery | A worker confirms an event only when it is done, so a killed worker's event goes to another one; repeating it does no harm | Kill a worker in the middle of a job |
| Semantic caching | Similar questions get the stored answer from Redis, without a call to the LLM | Ask the same thing in other words: about 0.1 s |
| Eventual consistency | New material shows up after a delay, and cached answers from before it no longer count | Change a file in `./drive` and sync |
| Observability | Every service exports metrics to Prometheus | Grafana shows latency, cache hits, backlog and errors live |

The commands for all of this are in [Try it](#try-it).

**Why this topic:** the lecture's content is spread over notes, slides and hours of recordings, which are hard to search. A question-answering system for it is useful in itself, and it needs many of the patterns from the lecture for a real reason: without a queue, one long recording would block everything else, and without a cache, every repeated question would cost another slow LLM call.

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
  E -->|embed| MR[(Docker Model Runner<br/>embedding + chat model)]
  E -->|upsert| QD[(Qdrant)]
  U[Browser] --> FE[Open WebUI :8085]
  FE -->|OpenAI-compatible API<br/>models lecture-rag/*| Q[query-api :8000]
  Q -->|embed question| MR
  Q -->|top-k| QD
  Q -->|OpenAI-compatible<br/>chat completions| MR
  Q -.->|or| LLM{{cloud LLM}}
  Q <-->|semantic cache<br/>vector search| R[(Redis)]
  E -->|bump corpus version| R
  P[Prometheus :9090] -->|scrape /metrics| Q
  P -->|scrape| F & E & T & QD
  G[Grafana :3000] --> P
```

| Service | What it does |
|---|---|
| `frontend` | Open WebUI, talks only to the query API. You chat as a normal user; the admin account is separate, and plugins, which would run Python in the container, are off |
| `query-api` | Answers questions (FastAPI). Speaks the OpenAI chat completions API to the UI and to the LLM, plus `/ask`, `/sync`, `/status` and `/files` for slides and videos |
| `fetcher` | Mirrors the repo and the Drive files into the `sources` volume (or watches `./drive`) and publishes one event per changed file |
| `transcriber` | Scalable worker: turns recordings into transcripts with timestamps |
| `embedder` | Scalable worker: chunks, embeds and writes to Qdrant |
| `qdrant` | Vector store |
| `redis` | Event streams, semantic cache, corpus version and locks |
| `prometheus`, `grafana` | Metrics and the dashboard |

## Run

You need Docker Compose 2.38 or newer and [Docker Model Runner](https://docs.docker.com/ai/model-runner/), which runs the models: in Docker Desktop 4.41 or newer, turn on *Settings → AI → Enable Docker Model Runner*; on Linux, install the `docker-model-plugin`. The containers need about 2 GB of memory, the models another 6 GB. The chat model can also be a cloud model from any provider with an OpenAI-compatible API (see [below](#where-the-models-run)).

Both models run locally: `ai/qwen3-embedding:4b-q4_K_M` for the embeddings and `ai/qwen3:4b-instruct-2507-q4_K_M` for the answers. Why these two: see [Choosing the embedding model](#choosing-the-embedding-model) and [Choosing the chat model](#choosing-the-chat-model).

The first start downloads Open WebUI (several GB) and 5 GB of models, so it takes a while.

Copy the example settings, then set the three passwords in `.env` (`WEBUI_USER_PASSWORD`, `WEBUI_ADMIN_PASSWORD` and `GRAFANA_ADMIN_PASSWORD`):

```bash
cp .env.example .env
```

Start the stack:

```bash
docker compose up --build
```

This builds our own services from source. Without `--build`, Compose pulls their images from the GitHub registry (x86 and ARM) and only builds what it can't pull:

```bash
docker compose up
```

Then open:

| | |
|---|---|
| Chat | <http://localhost:8085> (sign in as `user@localhost` with `WEBUI_USER_PASSWORD`) |
| Grafana dashboard | <http://localhost:3000> (no login needed to view) |
| Query API docs | <http://localhost:8000/docs> |
| Prometheus | <http://localhost:9090> |
| Qdrant | <http://localhost:6333/dashboard> |

On a fresh start, the chat UI comes up once the index has content, which takes a few minutes. If a port is taken, change it in `.env`. All ports are open on this machine only.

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

Both models are declared in the top-level `models` element of `compose.yaml`. Compose pulls them on the first start, and Docker Model Runner loads each one on its first request. It runs them with llama.cpp outside the containers: on Apple Silicon on the GPU, on Linux with an NVIDIA GPU there, otherwise on the CPU. Without a GPU, answers are slow: about 100 s on a server with 8 cores, so on a smaller machine raise `LLM_TIMEOUT` (180 s) or use a cloud chat model. Compose passes each service the address and name of its model (`EMBED_URL`, `EMBED_MODEL`, `LOCAL_LLM_URL`, `LOCAL_LLM_MODEL`).

- **Local** (default): `EMBED_MODEL` and `LOCAL_LLM_MODEL` in `.env` pick the models, any GGUF model from Docker Hub's `ai/` namespace or Hugging Face (`hf.co/...`).
- **Cloud chat model:** any provider with an OpenAI-compatible API, no code changes. Embeddings still run locally. The retrieved lecture passages are sent to the provider.

  ```dotenv
  LLM_BASE_URL=https://<provider>/v1
  LLM_MODEL=<model>
  LLM_API_KEY=<secret>
  ```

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
  -d '{"model": "lecture-rag/ai/qwen3:4b-instruct-2507-q4_K_M", "messages": [{"role": "user", "content": "Explain the CAP theorem."}]}' \
  | jq -r '.choices[0].message.content'
```

Ingestion runs in the background and can be poked at.

Sync now instead of waiting for `SYNC_INTERVAL` (15 min), with the *Sync now* button in the Grafana dashboard or from the command line:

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

The Grafana dashboard shows all of this live: requests, cache hits, latency per step, errors, stream lag, worker jobs and transcription speed. Its *Sync now* button calls the query API on port 8000; if you change `QUERY_API_PORT`, change the address in `monitoring/grafana/build_dashboard.py` too and run the script.

## Configuration

Everything is set in `.env`; [.env.example](.env.example) lists all options with their defaults.

- **Chat model.** `LLM_MODEL` is the default, or `LOCAL_LLM_MODEL` if it is empty. The model picker in the chat lists every chat model in Docker Model Runner, so a model added with `docker model pull` shows up within a minute. `LLM_MODELS` fixes the list instead.
- **Where the models run:** see [above](#where-the-models-run).
- **Sources.** `REPO_URL`, `REPO_BRANCH` and `REPO_INCLUDE` (which files of the repo), `GDRIVE_FOLDER_ID`, `GDRIVE_API_KEY` and `DRIVE_PATH` (see [Slides](#slides)), `SYNC_INTERVAL` in seconds, `FETCH_VIDEO` for the [recordings](#recordings).
- **Workers.** `CLAIM_IDLE_MS` (60000) is how long a job may run before another worker takes it over, so keep it above the longest job. `MAX_ATTEMPTS` (3) is how often a failing event is retried before it goes to the dead-letter stream.
- **Transcription.** `WHISPER_MODEL` (`small.en`), `WHISPER_COMPUTE_TYPE` (`float32`, about twice as fast as `int8` on ARM CPUs), `WHISPER_THREADS` (all cores).
- **Cache.** `CACHE_ENABLED` (true), `CACHE_THRESHOLD` (0.93), `CACHE_TTL` in seconds (86400), `REDIS_MAXMEMORY` (256mb). To empty the cache:

  ```bash
  docker compose exec redis redis-cli FT.DROPINDEX idx:rag_cache:2560 DD
  ```

- **Context size.** 8192 tokens for both models (`context_size` in `compose.yaml`).

## Data and secrets

- Secrets (passwords, API keys) are only in `.env`, which is git-ignored.
- The Drive API key only goes to the fetcher, in a request header, never in a URL or log line.
- Nothing from the lecture material is in this repo. Files in `./drive` are git-ignored; the services only mount the folder read-only. Everything the fetcher downloads (repo, Drive PDFs and videos) and the transcripts go into the `sources` volume.
- The query API serves the slides and recordings on localhost, so that citations can open the right page or second.
- Chat accounts and history are in the `open-webui-data` volume, cached answers in `redis-data`, metrics in `prometheus-data` (kept 15 days), the Whisper model in `whisper-models`.
- This deletes all of it, including the index (the models stay in Docker Model Runner, `docker model rm` removes them):

  ```bash
  docker compose down -v
  ```

## How it works

Compose starts things in order with `depends_on` conditions: Redis and Qdrant, then fetcher and embedder. The models aren't containers: Docker Model Runner runs them next to the stack. The query API only reports healthy once the index has content, and the chat UI waits for that.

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
- If Model Runner, Qdrant or Redis are unreachable, the event is retried indefinitely. Other errors are retried `MAX_ATTEMPTS` times, then the event goes to `rag:ingest:dead`.

**Chunking.** Markdown is split by heading and linked to the GitHub anchor. PDFs become one chunk per slide, cited as "Slide 12: …" and linked to that page of the PDF (Drive's viewer can't open a given page). Repeated slides like the agenda are indexed once. Slides that are only images, like screenshots, go through OCR (Tesseract, on the CPU). It keeps only the words it is sure about, so hand-drawn sketches still contribute little. Transcripts become windows of 60 s that overlap by 15 s, linked to the start of the window in the video.

### Semantic cache

Many students ask the same question in different words. The question gets embedded for retrieval anyway, so the query API first looks for a similar earlier question in Redis (vector search, cosine). If one is close enough, its answer comes back right away, without retrieval or LLM: about 0.1 s instead of 15–20 s.

- A cached answer only counts for the same chat model, embedding model and corpus version. The embedder bumps the version on every index change, so new material invalidates old answers. Entries also expire after `CACHE_TTL`.
- Only the first question of a chat is cached. Follow-ups depend on the conversation.
- The threshold of 0.93 is measured. With `qwen3-embedding:4b`, different questions on the same topic score up to 0.90 ("what is the twelve-factor app" vs. "what does its config factor say"), so 0.93 keeps a margin. Close rewordings score 0.97–0.99 and hit; looser ones score lower and go the normal way. The value depends on the embedding model: with `embeddinggemma:300m`, use 0.90.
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
| `rag_errors_total{stage}` | Questions that failed before the LLM: `embed` (Model Runner) or `retrieve` (Qdrant) |
| `rag_cache_entries`, `rag_index_chunks`, `rag_corpus_version` | State of cache and index |
| `fetch_runs_total{source, status}`, `fetch_changes_total{source, change}`, `fetch_duration_seconds{source}` | Sync runs, changed files and duration |
| `fetch_last_success_timestamp_seconds{source}`, `fetch_files{source}` | Freshness and size of each source |
| `ingest_jobs_total{op, outcome}`, `ingest_job_seconds{kind}`, `ingest_chunks_written_total{kind}` | Worker jobs, their duration and the chunks written |
| `ingest_stream_lag`, `ingest_stream_pending`, `ingest_dead_letters` | Backlog of each consumer group (label `job`) |
| `transcribe_audio_seconds_total`, `transcribe_busy_seconds_total` | Audio transcribed and time spent; their ratio is the speed |

## Choosing the embedding model

The embedding model decides which chunks the chat model gets to see. Every text embedding model in Ollama's library was tested on the course material (`embeddinggemma-2` in two of its four sizes, which ranked identically), against the native Ollama on an Apple M3 with 16 GB:

- 50 questions on slides, tutorials, docs and recordings, run against a fixed snapshot of the material (1385 chunks, December 2026).
- Every passage in a model's top 5 was graded once: 2 = answers the question, 1 = related, 0 = not. Claude did the grading, so the chat model plays no part and every model is judged by the same grades.
- **nDCG@5** rates the order of the top 5 (1.0 = the best possible). **Answered@5** is the share of questions with an answering passage in the top 5, i.e. questions the chat model can answer. Speed and memory come from Ollama while indexing.
- The top three ran three times each and returned the same top 5 every time.

| Model | nDCG@5 | Answered@5 | Recordings answered | Chunks/s | Query ms | Memory GB |
|---|---|---|---|---|---|---|
| qwen3-embedding:8b | 0.810 | 98% | 92% | 0.4 | 613.5 | 5.73 |
| **qwen3-embedding:4b** | 0.809 | 100% | 100% | 1.0 | 287.0 | 3.12 |
| embeddinggemma:300m | 0.778 | 100% | 100% | 19.0 | 27.4 | 0.69 |
| snowflake-arctic-embed2:568m | 0.765 | 100% | 100% | 9.5 | 34.7 | 0.69 |
| snowflake-arctic-embed:137m | 0.761 | 98% | 92% | 23.0 | 27.9 | 0.34 |
| snowflake-arctic-embed:335m | 0.751 | 96% | 92% | 9.5 | 33.5 | 0.63 |
| snowflake-arctic-embed:110m | 0.743 | 98% | 92% | 23.0 | 27.4 | 0.19 |
| bge-m3:567m | 0.733 | 100% | 100% | 9.4 | 32.9 | 0.69 |
| mxbai-embed-large:335m | 0.722 | 100% | 100% | 9.5 | 32.0 | 0.63 |
| bge-large:335m | 0.722 | 100% | 100% | 9.5 | 35.3 | 0.63 |
| embeddinggemma-2:270m | 0.716 | 98% | 100% | 15.5 | 23.7 | 0.35 |
| embeddinggemma-2:740m | 0.716 | 98% | 100% | 21.4 | 21.7 | 1.27 |
| nomic-embed-text | 0.712 | 98% | 100% | 27.8 | 25.3 | 0.34 |
| nomic-embed-text-v2-moe | 0.699 | 98% | 100% | 26.2 | 33.4 | 0.59 |
| snowflake-arctic-embed:33m | 0.690 | 96% | 100% | 83.4 | 12.7 | 0.05 |
| qwen3-embedding:0.6b | 0.673 | 96% | 85% | 10.7 | 43.7 | 1.24 |
| granite-embedding:30m | 0.663 | 92% | 85% | 94.3 | 11.2 | 0.03 |
| granite-embedding:278m | 0.654 | 90% | 77% | 30.1 | 24.5 | 0.19 |
| snowflake-arctic-embed:22m | 0.648 | 94% | 85% | 97.4 | 12.1 | 0.03 |
| all-minilm:33m | 0.636 | 94% | 92% | 64.6 | 11.7 | 0.05 |
| all-minilm:22m | 0.617 | 90% | 85% | 80.3 | 12.0 | 0.03 |
| paraphrase-multilingual:278m | 0.554 | 86% | 77% | 54.7 | 22.3 | 0.18 |

`qwen3-embedding:4b` and `:8b` score highest, and 8b is no better than 4b at twice the time and memory, so 4b is the default. It answers every question, the recordings included. Its lead over `embeddinggemma:300m` is small (for 4b minus Gemma, a paired bootstrap gives a 95% interval of −0.01 to +0.07 nDCG), and it costs speed: it indexes about 20 times slower, so the first run over the course material takes about an hour on the M3 with Ollama on the machine, and embedding a question takes 0.3 s instead of 0.03 s. On a smaller machine, `EMBED_MODEL=ai/embeddinggemma:bf16` (the tested `embeddinggemma:300m`) answers every question too and needs a fifth of the memory. `qwen3-embedding:0.6b`, used at first, answered 85% of the recording questions. The questions and grades are not in the repo, since they quote the course material.

## Choosing the chat model

The chat model only has to answer from the passages it gets, so a small one may be enough. Eleven local models up to 27B parameters were tested on the same 50 questions, against the native Ollama on the M3 with nothing else running:

- Every model got the same top 6 passages of `embeddinggemma:300m` (the embedding model at the time) and the query API's own prompt (temperature 0.2), so only the chat model differs.
- Claude graded each answer without knowing the model: **Correct** (right and complete), **Faithful** (nothing beyond the passages) and **Citations** (cites passages that support it). **Score** is the mean of correct (0–2) / 2.
- Each answer could take up to 300 s. Answers that took longer count as wrong.

| Model | Score | Correct | Faithful | Citations | Median s |
|---|---|---|---|---|---|
| bonsai-2:27b | 1.00 | 100% | 100% | 100% | 178.0 |
| ornith-1.5:9b | 0.98 | 98% | 98% | 98% | 59.1 |
| qwen3:14b | 0.97 | 96% | 96% | 98% | 147.1 |
| phi4:14b | 0.97 | 96% | 90% | 98% | 100.9 |
| gemma4:e4b | 0.97 | 96% | 96% | 98% | 40.8 |
| gemma4:12b | 0.97 | 96% | 100% | 98% | 93.5 |
| ministral-3:14b | 0.96 | 92% | 88% | 100% | 72.1 |
| **qwen3:4b-instruct-2507-q4_K_M** | 0.94 | 90% | 92% | 96% | 16.0 |
| nemotron-3.5-bolt:e4b | 0.93 | 88% | 94% | 98% | 27.8 |
| qwen3.5:9b | 0.80 | 80% | 100% | 80% | 212.6 |
| granite4.2:8b | 0.80 | 80% | 100% | 80% | 181.5 |

Nearly every model answers nearly every question, so speed decides. `qwen3:4b-instruct` answers in 16 s (at most 30 s), well within `LLM_TIMEOUT`. `gemma4:e4b` is the best step up, but it takes about 2.5 times as long, and its gain is three questions: a paired bootstrap puts it at 0.00 to +0.07 over qwen3:4b. The larger models need one to three minutes per answer, because they barely fit into 16 GB and the Mac starts swapping. `qwen3.5:9b` and `granite4.2:8b` reason at length before answering and ran out of time on 10 questions each; every answer they did finish was correct.

Both tests ran on Ollama, before the switch to Docker Model Runner. Both use llama.cpp and the same Q4_K_M model files; the embeddings of both are identical.

## Versions

All images and models are pinned, no `latest` tags: `qdrant/qdrant:v1.21.0`, `ghcr.io/open-webui/open-webui:v0.14.3`, `redis:8.12.2`, `prom/prometheus:v3.17.0`, `grafana/grafana:13.4.1`, `python:3.15.3-slim-trixie` (transcriber: `3.14.11`, since `onnxruntime` has no package for 3.15 yet), `ai/qwen3-embedding:4b-q4_K_M`, `ai/qwen3:4b-instruct-2507-q4_K_M`, Whisper `small.en` at a fixed Hugging Face revision. Python packages are pinned in each service's `requirements.txt`.

Our own images carry the version in `IMAGE_TAG`. Pushing a Git tag like `v0.7.0` builds them and pushes them to the registry ([images.yml](.github/workflows/images.yml)); a new version needs a new tag there and in `compose.yaml` and `.env.example`.
