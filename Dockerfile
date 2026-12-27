# Non-root production Dockerfile for Twiggy Genie
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    HOST=0.0.0.0 \
    DATABASE_URL=sqlite:////data/twiggy.db \
    DATASET_DIR=/app/twiggy_genie_v1

WORKDIR /app

# Create non-root user and writable /data directory for persistent SQLite volume
RUN groupadd -r twiggy && useradd -r -g twiggy -d /app -s /sbin/nologin twiggy \
    && mkdir -p /data /app \
    && chown -R twiggy:twiggy /data /app

COPY requirements.txt requirements-lock.txt* ./
RUN if [ -f requirements-lock.txt ]; then pip install -r requirements-lock.txt; else pip install -r requirements.txt; fi

COPY app ./app
COPY web ./web
COPY scripts ./scripts

# Optional: copy dataset only at build time when present (never commit dataset to public git!)
# In cloud deployment, mount or provide DATASET_DIR containing restaurants.json and dishes.json.

RUN chown -R twiggy:twiggy /app /data

USER twiggy

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\",\"8000\")}/health', timeout=3)"

# Single async Uvicorn worker as required by the architecture brief
CMD ["sh", "-c", "python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
