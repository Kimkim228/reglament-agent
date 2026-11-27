FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=180

WORKDIR /srv

COPY requirements.txt requirements-embeddings.txt ./
RUN pip install --retries 10 -r requirements.txt -r requirements-embeddings.txt

COPY app ./app
COPY web ./web
COPY data/glossary.yaml data/divisions.yaml ./data/

# Регламенты и база лежат в томах: документы заказчика не входят в образ и в репозиторий
ENV REGULATIONS_DIR=/data/regulations \
    VAR_DIR=/data/var \
    EMBED_CACHE_DIR=/data/models

RUN useradd --create-home --uid 10001 app && mkdir -p /data/regulations /data/var /data/models && chown -R app:app /data
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
