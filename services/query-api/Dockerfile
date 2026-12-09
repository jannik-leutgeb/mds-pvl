FROM python:3.14.10-slim-trixie

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY services/query-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/ragcommon.py services/query-api/app.py services/query-api/cache.py ./

USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/readyz', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
