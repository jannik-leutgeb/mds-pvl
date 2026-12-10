FROM python:3.14.10-slim-trixie

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app \
 && mkdir /sources && chown app /sources
WORKDIR /app
COPY services/fetcher/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/ragcommon.py services/fetcher/fetch.py ./

USER app
EXPOSE 9100
CMD ["python", "fetch.py"]
