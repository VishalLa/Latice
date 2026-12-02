# syntax=docker/dockerfile:1.7
FROM python:3.11-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STORAGE_DIR=/data/uploads

WORKDIR /app
COPY ledger/requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system -r requirements.txt
COPY app/shared/ app/shared/
COPY schema/ schema/
COPY ledger/ ledger/

RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /data/uploads \
    && chown -R appuser:appuser /app /data

USER appuser
CMD ["celery", "-A", "ledger.celery_app:celery_app", "worker", \
     "-Q", "ledger.queue", "-n", "ledger@%h", "-c", "2", "--loglevel=info"]
