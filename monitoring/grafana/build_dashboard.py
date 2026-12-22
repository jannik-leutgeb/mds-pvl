"""Generates monitoring/grafana/dashboards/lecture-rag.json (provisioned into Grafana).

    python3 monitoring/grafana/build_dashboard.py monitoring/grafana/dashboards/lecture-rag.json
"""
import json, sys
DS = {"type": "prometheus", "uid": "prometheus"}
panels, pid = [], [0]

def nid():
    pid[0] += 1; return pid[0]

def t(expr, legend="", instant=False):
    d = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": chr(65 + len(cur))}
    if instant: d["instant"] = True; d["range"] = False
    cur.append(d); return d

def stat(title, targets, x, y, w=4, h=4, unit="short", decimals=None, desc="", thresholds=None):
    p = {"id": nid(), "type": "stat", "title": title, "description": desc, "datasource": DS,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
         "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                     "colorMode": "value", "graphMode": "none", "textMode": "auto", "justifyMode": "center"},
         "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "thresholds"},
                         "thresholds": thresholds or {"mode": "absolute", "steps": [{"color": "blue", "value": None}]}},
                         "overrides": []}}
    if decimals is not None: p["fieldConfig"]["defaults"]["decimals"] = decimals
    panels.append(p)

def ts(title, targets, x, y, w=12, h=8, unit="short", desc="", stack=False, bars=False, overrides=None):
    panels.append({"id": nid(), "type": "timeseries", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
        "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "palette-classic"},
            "custom": {"drawStyle": "bars" if bars else "line", "lineWidth": 2, "fillOpacity": 60 if bars else 10,
                       "showPoints": "never", "spanNulls": True,
                       "stacking": {"mode": "normal" if stack else "none", "group": "A"}}},
            "overrides": overrides or []}})

def row(title, y):
    panels.append({"id": nid(), "type": "row", "title": title, "collapsed": False,
                   "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []})

def color(name, c):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}

STATE_COLORS = [color("hit", "green"), color("miss", "orange"), color("skip", "blue"),
                color("disabled", "purple"), color("error", "red")]
R = "$__range"

row("Overview (selected time range)", 0)
cur = []; stat("Questions answered", [t(f'round(sum(increase(rag_requests_total[{R}])))', instant=True)], 0, 1)
cur = []; stat("Cache hit rate", [t(f'sum(increase(rag_requests_total{{cache="hit"}}[{R}])) / sum(increase(rag_requests_total{{cache=~"hit|miss"}}[{R}]))', instant=True)],
               4, 1, unit="percentunit", decimals=0,
               desc="Hits among cacheable questions (first questions of a chat). Follow-ups are never cached.",
               thresholds={"mode": "absolute", "steps": [{"color": "orange", "value": None}, {"color": "green", "value": 0.3}]})
cur = []; stat("Median answer time · hit", [t(f'histogram_quantile(0.5, sum by (le) (increase(rag_request_seconds_bucket{{cache="hit"}}[{R}])))', instant=True)],
               8, 1, unit="s", decimals=2, thresholds={"mode": "absolute", "steps": [{"color": "green", "value": None}]})
cur = []; stat("Median answer time · miss", [t(f'histogram_quantile(0.5, sum by (le) (increase(rag_request_seconds_bucket{{cache="miss"}}[{R}])))', instant=True)],
               12, 1, unit="s", decimals=1, thresholds={"mode": "absolute", "steps": [{"color": "orange", "value": None}]})
cur = []; stat("Cached answers", [t('rag_cache_entries', instant=True)], 16, 1, w=3)
cur = []; stat("Indexed chunks", [t('rag_index_chunks', instant=True)], 19, 1, w=3)
cur = []; stat("Corpus version", [t('rag_corpus_version', instant=True)], 22, 1, w=2,
               desc="Bumped by the embedder whenever the index changes; older cached answers stop matching.")

row("Traffic and latency", 5)
cur = []; ts("Questions per minute by cache result", [t('sum by (cache) (rate(rag_requests_total[$__rate_interval])) * 60', "{{cache}}")],
             0, 6, unit="short", stack=True, bars=False, overrides=STATE_COLORS,
             desc="hit = answered from the semantic cache · miss = retrieval + LLM, then cached · skip = follow-up question (not cacheable) · error = Redis down, cache bypassed")
cur = []; ts("Answer time p50 / p95 by cache result", [
                t('histogram_quantile(0.5, sum by (le, cache) (rate(rag_request_seconds_bucket[$__rate_interval])))', "p50 {{cache}}"),
                t('histogram_quantile(0.95, sum by (le, cache) (rate(rag_request_seconds_bucket[$__rate_interval])))', "p95 {{cache}}")],
             12, 6, unit="s", desc="Server-side time until the answer is complete (streaming included).")
cur = []; ts("Pipeline stages p95", [
                t('histogram_quantile(0.95, sum by (le, stage) (rate(rag_stage_seconds_bucket[$__rate_interval])))', "{{stage}}"),
                t('histogram_quantile(0.95, sum by (le) (rate(rag_generate_seconds_bucket[$__rate_interval])))', "generate (LLM)")],
             0, 14, unit="s", desc="embed = question embedding (Model Runner) · cache = Redis vector lookup · retrieve = Qdrant search · generate = chat model")
cur = []; ts("LLM answer time p50 by model", [
                t('histogram_quantile(0.5, sum by (le, model) (rate(rag_generate_seconds_bucket[$__rate_interval])))', "{{model}}")],
             12, 14, unit="s")

row("Quality signals", 22)
cur = []; ts("Similarity of the closest cached question", [
                t('histogram_quantile(0.5, sum by (le) (rate(rag_cache_similarity_bucket[$__rate_interval])))', "p50"),
                t('histogram_quantile(0.9, sum by (le) (rate(rag_cache_similarity_bucket[$__rate_interval])))', "p90"),
                t('rag_cache_threshold', "hit threshold")],
             0, 23, w=8, unit="percentunit",
             desc="Where lookups land relative to the threshold: helps tune CACHE_THRESHOLD.",
             overrides=[color("hit threshold", "red")])
cur = []; ts("Best retrieved chunk score", [
                t('histogram_quantile(0.5, sum by (le) (rate(rag_retrieval_top_score_bucket[$__rate_interval])))', "p50"),
                t('histogram_quantile(0.1, sum by (le) (rate(rag_retrieval_top_score_bucket[$__rate_interval])))', "p10")],
             8, 23, w=8, unit="percentunit",
             desc="Cosine similarity of the top chunk. Low values hint at questions the material does not cover.")
cur = []; ts("Errors per minute", [
                t('sum by (model) (rate(rag_llm_errors_total[$__rate_interval])) * 60', "LLM {{model}}"),
                t('sum(rate(rag_requests_total{cache="error"}[$__rate_interval])) * 60', "cache bypassed (Redis down)")],
             16, 23, w=8, unit="short")
cur = []; stat("Scrape targets up", [t('up', "{{job}}", instant=True)], 0, 31, w=24, h=3,
               thresholds={"mode": "absolute", "steps": [{"color": "red", "value": None}, {"color": "green", "value": 1}]})
panels[-1]["fieldConfig"]["defaults"]["mappings"] = [{"type": "value", "options": {"0": {"text": "down"}, "1": {"text": "up"}}}]

row("Ingestion (write path)", 34)
cur = []; stat("Backlog", [t('max by (job) (ingest_stream_lag) + max by (job) (ingest_stream_pending)', "{{job}}", instant=True)], 0, 35,
               desc="Events waiting for a worker plus events being processed (Redis Streams consumer group).",
               thresholds={"mode": "absolute", "steps": [{"color": "green", "value": None}, {"color": "orange", "value": 1}]})
cur = []; stat("Workers", [t('count by (job) (up{job=~"embedder|transcriber"} == 1)', "{{job}}", instant=True)], 4, 35,
               desc="Replicas found via DNS: docker compose up --scale embedder=N")
cur = []; stat("Dead letters", [t('max(ingest_dead_letters)', instant=True)], 8, 35,
               desc="Events that failed MAX_ATTEMPTS times: inspect with XRANGE rag:ingest:dead - +",
               thresholds={"mode": "absolute", "steps": [{"color": "green", "value": None}, {"color": "red", "value": 1}]})
cur = []; stat("Last successful sync", [t('time() - fetch_last_success_timestamp_seconds', "{{source}}", instant=True)], 12, 35, w=8,
               unit="s", decimals=0, desc="Age of the last successful sync per source.",
               thresholds={"mode": "absolute", "steps": [{"color": "green", "value": None}, {"color": "orange", "value": 3600}]})
cur = []; stat("Files mirrored", [t('fetch_files', "{{source}}", instant=True)], 20, 35, w=4)
cur = []; ts("Ingestion events per minute by outcome", [
                t('sum by (job, outcome) (rate(ingest_jobs_total[$__rate_interval])) * 60', "{{job}} {{outcome}}")],
             0, 39, w=8, desc="indexed / unchanged / transcribed / cached / stale / deleted = done · retry = dependency down or source busy · failed / dead = bad event")
cur = []; ts("Backlog", [t('max by (job) (ingest_stream_lag)', "{{job}} not yet delivered"),
                         t('max by (job) (ingest_stream_pending)', "{{job}} being processed")], 8, 39, w=8,
             desc="Stop the embedder and sync: the backlog grows. Start it (or scale it): it drains.")
cur = []; ts("Time per ingestion event p95", [
                t('histogram_quantile(0.95, sum by (le, kind) (rate(ingest_job_seconds_bucket[$__rate_interval])))', "{{kind}}")],
             16, 39, w=8, unit="s")
cur = []; ts("Transcription speed", [
                t('sum(rate(transcribe_audio_seconds_total[30m])) / sum(rate(transcribe_busy_seconds_total[30m]))', "x realtime")],
             0, 47, w=12, unit="short",
             desc="Seconds of audio per second of work, over the last 30 minutes. Below 1, transcription falls behind the recordings.")
cur = []; ts("Audio transcribed", [t('sum(transcribe_audio_seconds_total) / 3600', "hours")], 12, 47, w=12, unit="short",
             desc="Hours of recordings transcribed since the transcribers started.")

json.dump({"uid": "lecture-rag", "title": "Lecture RAG", "tags": ["rag", "semantic-cache"],
           "timezone": "browser", "schemaVersion": 41, "version": 1, "editable": False,
           "refresh": "10s", "time": {"from": "now-1h", "to": "now"},
           "panels": panels, "templating": {"list": []}, "annotations": {"list": []}},
          open(sys.argv[1], "w"), indent=2)
print(len(panels), "panels")
