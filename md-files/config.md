# FinSync configuration and setup

This page collects the environment variables and setup notes for the backend. Keep real credentials in local environment files or a deployment secret manager; never commit them. The backend reads `Backend/.env`. The frontend is maintained separately and reads its own environment file.

## Backend environment

Create `Backend/.env` with the values for your setup. The repository does not currently include a backend `.env.example`; use the examples below as templates and replace every sample secret/password.

### Required secrets and services

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | Flask/application signing secret. In non-debug mode, use a random value of at least 32 characters. |
| `JWT_SECRET_KEY` | JWT signing secret; must be different from `SECRET_KEY` and at least 32 characters outside debug mode. |
| `REDIS_URL` | Redis connection URL for Celery. Include the Redis password in the URL when Redis authentication is enabled. |
| `DATABASE_URL` | Optional PostgreSQL connection URL. Use this **or** the `POSTGRES_*` settings below. SQLite is accepted for local development; PostgreSQL is the supported database. |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB` | Alternative PostgreSQL connection settings. The host is usually `localhost` for a local service and `postgres_db` in Compose. |
| `REDIS_PASSWORD` | Compose Redis container password. Set `REDIS_URL` to use the same password. Not needed when connecting to a local Redis instance without authentication. |

Example for local PostgreSQL and Redis:

```dotenv
POSTGRES_USER=finsync
POSTGRES_PASSWORD=replace-with-a-local-database-password
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=finsync
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=replace-with-a-random-secret-at-least-32-characters
JWT_SECRET_KEY=replace-with-a-different-random-secret-at-least-32-characters
```

For Docker Compose, use the Compose service hostnames and Redis authentication:

```dotenv
POSTGRES_USER=finsync
POSTGRES_PASSWORD=replace-with-a-strong-database-password
POSTGRES_HOST=postgres_db
POSTGRES_PORT=5432
POSTGRES_DB=finsync
REDIS_PASSWORD=replace-with-a-strong-redis-password
REDIS_URL=redis://:replace-with-a-strong-redis-password@redis_server:6379/0
SECRET_KEY=replace-with-a-random-secret-at-least-32-characters
JWT_SECRET_KEY=replace-with-a-different-random-secret-at-least-32-characters
```

If a password contains URL-reserved characters, percent-encode it inside `REDIS_URL`. Do not use the example values in a shared or production deployment.

### Optional backend settings

Blank values and defaults shown here are implemented defaults, not necessarily suitable production values.

| Variable | Default | Description |
| --- | --- | --- |
| `CORS_ALLOWED_ORIGINS` | blank (CORS disabled) | Comma-separated browser origins, including scheme and port where applicable. Use the exact frontend origin(s); avoid `*` in production. |
| `DEBUG` | `false` | Enables debug behavior. Do not enable in production. |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Bind address and port for the development `main.py` entry point. |
| `JWT_ACCESS_TOKEN_MINUTES` | `60` | JWT access-token lifetime in minutes. |
| `MAX_UPLOAD_MB` | `50` | Maximum request upload size in megabytes. |
| `LOG_LEVEL` | `INFO` (development server); `info` (Gunicorn) | Application/server logging threshold. |
| `WEB_CONCURRENCY`, `GUNICORN_THREADS` | CPU-based worker count (max 9), `2` | Gunicorn worker and thread counts. |
| `STORAGE_DIR` | `storage` locally; `/data/uploads` in containers | Shared directory for uploaded inputs and generated artifacts. All relevant workers must access the same storage. |
| `BILL_UPLOAD_FOLDER` | legacy storage fallback | Used as a storage-path fallback when `STORAGE_DIR` is not set. Prefer `STORAGE_DIR`. |
| `BILL_SCAN_SESSION_TTL_SECONDS` | `1800` | Bill-scan session lifetime. |
| `BILL_SCAN_SESSION_KEY_PREFIX` | `lattic:bill_scan:session:` | Redis key namespace for bill-scan sessions. |
| `EMAIL_USER`, `EMAIL_PASS`, `EMAIL_OTP_SALT` | unset | SMTP account credentials and signing salt for email verification. Configure these to deliver verification emails. |
| `EMAIL_SMTP_HOST`, `EMAIL_SMTP_PORT` | `smtp.gmail.com`, `587` | SMTP server settings. |
| `EMAIL_VERIFICATION_URL` | `http://localhost:8000/auth/verify-email` | Verification endpoint included in verification links; set the public backend URL when deployed. |
| `OLLAMA_URL`, `OLLAMA_NAME` | local/container-aware URL, `gemma3:4b` | Optional local model service and model name for matching assistance. |
| `POOL_WORKERS` | unset | Optional database pool-worker setting. |
| `LOG_TDS` | enabled (`1`) | Set to `0` to disable TDS pipeline logging. |
| `API_BASE_URL` | `http://127.0.0.1:8000` | Optional base URL for the backend's development dashboard script. |

The settings model also declares `ALGORITHM` (`HS256`), `LOG_FILE`, `LOG_FORMAT`, and `SCHEDULER_API_ENABLED` as compatibility/legacy fields; they are not used by the active API setup paths. `SQLALCHEMY_SYNC_DATABASE_URI` and `SQLALCHEMY_ASYNC_DATABASE_URI` are derived from the database settings and should not be set directly.

### Rate limits, run quota, and queue names

| Variable | Default | Description |
| --- | --- | --- |
| `RATELIMIT_ENABLED` | `true` | Enable API rate limiting. |
| `RATELIMIT_REDIS_URL` | derived from `REDIS_URL`, database index `1` | Optional separate Redis URL for rate-limit storage. |
| `RATELIMIT_REDIS_DB` | `1` | Redis database index used when deriving the rate-limit URL. |
| `RATELIMIT_DEFAULT` | `200 per minute` | Global per-IP limit. |
| `RATELIMIT_AUTH` | `5 per minute` | Authentication-route limit. |
| `RATELIMIT_HEAVY` | `10 per hour` | Limit for heavy work such as uploads and report requests. |
| `RATELIMIT_NORMAL` | `60 per minute` | Limit for ordinary authenticated actions. |
| `RATELIMIT_POLL` | `120 per minute` | Limit for status polling. |
| `MAX_ACTIVE_RUNS_PER_USER` | `3` | Maximum active reconciliation submissions per user. |
| `ACTIVE_RUN_TTL_SECONDS` | `7200` | Redis lifetime for active-run quota tracking. |
| `Q_ENTRY`, `Q_OCR`, `Q_MATCHER`, `Q_AI`, `Q_LEDGER`, `Q_SERVICE`, `Q_DB`, `Q_REPORT` | `entry_point.queue`, `ocr.queue`, `matcher.queue`, `ai.queue`, `ledger.queue`, `service.queue`, `db_storage.queue`, `report.queue` | Celery queue names. If changed, keep producer routing and worker subscriptions consistent. |

## Local backend setup

Requirements: Python `>=3.10,<3.13`, PostgreSQL, and Redis. Docker and Docker Compose are optional for a containerized setup; Ollama is optional for local-model assistance.

From `Backend/`, create and activate a virtual environment, install the declared requirements, and configure `.env` using the local example above. Start PostgreSQL and Redis, then run:

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r req.txt
python manage_db.py
python main.py
```

Run the workers needed for your workflows in separate terminals:

```sh
celery -A entry_point.celery_app:celery_app worker --loglevel=info --queues=entry_point.queue,ocr.queue
celery -A matcher.celery_app:celery_app worker --loglevel=info --queues=matcher.queue
celery -A service.celery_app:celery_app worker --loglevel=info --queues=service.queue,db_storage.queue
```

The legacy worker handles retained AI, ledger, and report queues when those workflows are needed:

```sh
celery -A app.celery worker --loglevel=info --queues=ai.queue,ledger.queue,report.queue
```

The development API listens on `http://localhost:8000` by default. See the [main README](../README.md) for the architecture overview and the [API reference](../API_REFERENCE.md) for routes and request details.

## Docker Compose settings

From `Backend/`, provide a Compose-compatible `.env` (see the Docker example above) and start the services:

```sh
docker compose -f docker-compose.yml up --build
```

Compose exposes the API at `http://localhost:8000` on the local machine. PostgreSQL, Redis, file storage, OCR models, and Ollama data use named volumes. The API and workers use `/data/uploads` for shared files; do not split workers across hosts unless the file storage is replaced with shared object storage.

Compose-only tuning variables:

| Variable | Default | Description |
| --- | --- | --- |
| `TAG` | `latest` | Image tag used by the services. |
| `ENTRY_CONCURRENCY` | `2` | Entry-point/OCR worker concurrency. |
| `MATCHER_CONCURRENCY` | `2` | Matcher worker concurrency. |
| `SERVICE_CONCURRENCY` | `2` | Service and database worker concurrency. |
| `CELERY_CONCURRENCY` | `2` | Legacy worker concurrency. |

The Compose stack starts Ollama and pulls the model named by `OLLAMA_NAME` for the matcher. To omit local-model assistance, use a deployment configuration that does not require the Ollama/model services and leave the matcher configured without a reachable model.

## Frontend environment

The Vue frontend is a separate codebase/deployment. Configure its environment in that project:

| Variable | Example | Description |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` | Backend API base URL used by the browser client. |
| `VITE_PUBLIC_APP_ORIGIN` | `https://your-public-frontend.example` | Public HTTPS frontend origin used to create phone-scannable bill-scan links. |

When developing on `http://localhost:5173` against the API, set backend `CORS_ALLOWED_ORIGINS=http://localhost:5173`. Camera access requires HTTPS or localhost. Set backend CORS to the exact deployed frontend origin and ensure the deployment permits the bill-scan `X-Scan-Token` header.
