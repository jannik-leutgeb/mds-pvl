FROM python:3.14.10-slim-trixie

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY services/embedder/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/ragcommon.py shared/ensure_models.py shared/streamworker.py \
     services/embedder/chunking.py services/embedder/slides.py services/embedder/transcripts.py \
     services/embedder/embedder.py ./

EXPOSE 9100

USER app
CMD ["python", "embedder.py"]
