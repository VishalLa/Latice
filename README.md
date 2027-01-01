# FinSync

FinSync is a bookkeeping and reconciliation platform for small businesses, accountants, and finance teams. It brings bank reconciliation, bill processing, accounting, GST/ITC workflows, payments, and firm collaboration into one product.

The backend project contains the Python source. The Vue web client is maintained and deployed separately; it uses the backend's HTTP API. This README is the main project and documentation entry point.

**Live demo:** [FinSync](https://bank-rec-frontend.vercel.app)

## Product at a glance

- Reconcile bank statements with accounting ledger records and review the results.
- Process bills and use their records in accounting and GST workflows.
- Review journals, trial balances, TDS, GST returns, ITC, and payment links.
- Work in personal or firm/client workspaces with role-based access and review.
- Submit longer-running processing as background work and follow its status.

See the [product overview](md-files/product-overview.md) for user capabilities and workspace concepts.

## System design

The browser client calls the Flask API. The API submits background work through Redis/Celery. Workload-specific workers communicate through task messages and shared file storage; the service worker owns database access. Ledger is a domain package used by backend workflows, while legacy ledger/report queues are consumed by the legacy worker.

```mermaid
flowchart LR
    User[User] --> Web[Vue web client<br/>separate codebase]
    Web -->|HTTP / JWT| API[Flask API<br/>api/]
    API -->|submit work / service RPC| Redis[(Redis<br/>Celery broker and result backend)]

    Redis -->|entry_point.queue, ocr.queue| Entry[Entry-point worker<br/>entry_point/]
    Entry -->|normalized files| Files[(Shared file storage)]
    Entry -->|matcher tasks| Redis

    Redis -->|matcher.queue| Matcher[Matcher worker<br/>matcher/]
    Matcher -->|results / persistence tasks| Redis
    Matcher -. optional local assistance .-> Ollama[Ollama]

    Redis -->|service.queue, db_storage.queue<br/>and tasks.*| Service[Service worker<br/>service/ and service/task/]
    Service -->|read/write| DB[(PostgreSQL)]
    Service -->|coordinate workflows| Ledger[Ledger domain package<br/>ledger/]
    Service --> Files

    Redis -->|ledger.queue, ai.queue, report.queue| Legacy[Legacy worker]
    Legacy --> Ledger
    Legacy --> Files
    Entry --> Files
    Matcher --> Files
```

The diagram is a logical overview: Celery queues are routed to worker groups, and task messages generally carry IDs and file references rather than uploaded file contents. The service worker handles database-backed tasks. See the [system design](md-files/system-design.md) and [backend overview](md-files/backend-overview.md) for component and task-flow details.

## Getting started

For prerequisites, environment variables, local setup, and Docker Compose, see [configuration and setup](md-files/config.md). The API requires configured secrets and Redis; database-backed workflows also require PostgreSQL.

## Documentation

- [Product overview](md-files/product-overview.md) — user needs, product capabilities, and workspace concepts.
- [Backend overview](md-files/backend-overview.md) — API, entry-point, matcher, ledger, service/tasks, workers, and persistence.
- [Frontend overview](md-files/frontend-overview.md) — web client structure and API boundary; frontend source is maintained separately.
- [System design](md-files/system-design.md) — components, queues, and asynchronous request flow.
- [Typical workflows](md-files/workflows.md) — workspace setup, reconciliation, bills, returns, and background tasks.
- [Configuration and setup](md-files/config.md) — environment variables, secrets, local setup, and Compose settings.
- [API reference](API_REFERENCE.md) — endpoints, request fields, firm scoping, reports, and async workflows.

The matcher and ledger packages also have implementation notes: [matcher README](matcher/README.md) and [ledger README](ledger/README.md).

## Scope

These pages document the product and system at a shareable, high level. They are not a substitute for deployment-specific operations guidance and do not publish credentials, customer data, or detailed internal processing rules.
