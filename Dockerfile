FROM python:3.12-slim AS catalogue
WORKDIR /seed
COPY scripts/fetch_data.py .
RUN python fetch_data.py --out /seed/catalogue

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATASET_DIR=/app/twiggy_genie_v1 HOST=0.0.0.0 PORT=8000
WORKDIR /app
RUN groupadd --gid 10001 twiggy && useradd --uid 10001 --gid 10001 -M -s /usr/sbin/nologin twiggy \
    && mkdir /data && chown twiggy:twiggy /data
COPY requirements-lock.txt ./
RUN python -m pip install --no-cache-dir -r requirements-lock.txt
COPY --from=catalogue /seed/catalogue ./twiggy_genie_v1
COPY app ./app
COPY web ./web
USER twiggy
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.getenv('PORT','8000')+'/health', timeout=3)"
CMD ["sh","-c","export DATABASE_URL=${DATABASE_URL:-sqlite:////data/twiggy.db}; exec python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
