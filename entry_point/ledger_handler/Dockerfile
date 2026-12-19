FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STORAGE_DIR=/data/uploads

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY entry_point/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/shared/ app/shared/
COPY schema/ schema/
COPY entry_point/ entry_point/

RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /data/uploads /home/appuser/.paddleocr \
    && chown -R appuser:appuser /app /data /home/appuser

USER appuser
CMD ["celery", "-A", "entry_point.celery_app:celery_app", "worker", \
     "-Q", "entry_point.queue", "-n", "entry@%h", "-c", "2", "--loglevel=info"]
