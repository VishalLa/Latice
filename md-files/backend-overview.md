# FinSync backend overview

The backend is a Python application with a Flask HTTP API and Celery workers coordinated through Redis. The API authenticates and validates requests, applies workspace access rules, and either serves an interactive operation or schedules work. PostgreSQL stores structured application data; shared file storage holds source uploads and generated artifacts used by workers.

## Main components

| Component | Responsibility |
| --- | --- |
| `api/` | Flask routes, authentication, request validation, workspace scoping, and task submission/status access. |
| `entry_point/` | Loads and normalizes bank/ledger files and provides bill/document OCR processing. Its workers consume the entry and OCR queues. |
| `matcher/` | Reconciliation stages for normalized bank and ledger inputs; can use optional local-model assistance. |
| `ledger/` | Domain capabilities for journals, general ledger, TDS, GST, ITC, payments, profiles, and firm rules. It is a domain package, not the database-owning service. |
| `service/` and `service/task/` | Orchestrate application workflows and Celery tasks, handle service calls, and own database-backed persistence. |
| `database/` | SQLAlchemy models for user, workspace, accounting, and workflow data. |
| `app/shared/` | Shared configuration loading, task/message contracts, file storage, Celery setup, rate limiting, and active-run quota support. |

## Worker and queue layout

Celery routes task-name prefixes to queues. In the Compose deployment, the worker groups subscribe as follows:

| Worker group | Queues | Main responsibility |
| --- | --- | --- |
| Entry worker | `entry_point.queue`, `ocr.queue` | Parse uploaded statements/ledgers and process document/OCR tasks. |
| Matcher worker | `matcher.queue` | Match normalized bank and ledger records. |
| Service worker | `service.queue`, `db_storage.queue` | Coordinate service workflows and persist database-backed inputs/results. This is the Compose worker with PostgreSQL credentials. |
| Legacy worker | `ai.queue`, `ledger.queue`, `report.queue` | Run retained AI, ledger, and report tasks. |

The `tasks.*` task-name prefix is routed to `service.queue`. Queue names and worker subscriptions must remain aligned. The `ledger/` package supplies domain logic; database transactions and persisted user data belong to services.

## Reconciliation task flow

```text
API → entry worker → service worker (persist normalized inputs)
    → matcher worker → service worker (persist results and update run state)
```

The API stores uploads in shared file storage and submits task messages with identifiers and file references. The entry worker normalizes the files, the service worker persists inputs, and matching begins after that persistence step. Matcher results are handed back to service tasks for persistence. The API exposes progress and results for the client to retrieve.

For bill processing and reports, task sequences differ by workflow, but follow the same general pattern: accept a request, queue work, share files through configured storage, and return a task reference/status. Workers share the same storage volume. The API, entry, and matcher workers do not own PostgreSQL persistence; service code performs database-backed work.

## Data, access, and operational boundaries

- PostgreSQL stores users, business profiles, firm/client workspaces, accounting records, and workflow history.
- Shared storage holds uploaded inputs, normalized files, and generated reports. Storage must be accessible to every worker that needs those files.
- Redis provides the Celery broker/result backend and supports selected operational state such as rate-limit and run-quota tracking.
- Authentication and workspace/role checks are enforced at the API boundary; firm/client operations are scoped to the requesting user and selected workspace.
- Long-running document, reconciliation, and report work is kept out of normal request processing.
- Ollama can provide optional local-model assistance; the core architecture does not require a hosted model provider.

## Configuration and running

Environment variables, secrets, local setup, frontend API settings, and Docker Compose configuration are collected in [configuration and setup](config.md). This overview intentionally avoids duplicating configuration examples. For route details, see the [API reference](../API_REFERENCE.md).
