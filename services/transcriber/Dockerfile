FROM python:3.14.10-slim-trixie

RUN useradd --create-home --uid 10001 app \
 && mkdir /models /sources && chown app /models /sources
WORKDIR /app
COPY services/transcriber/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/ragcommon.py shared/streamworker.py services/transcriber/transcriber.py ./

EXPOSE 9100

USER app
CMD ["python", "transcriber.py"]
