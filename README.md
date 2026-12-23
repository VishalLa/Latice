# FinSync

> **Architecture showcase:** The source code for this project is maintained privately. This README describes the product, system design, and API capabilities.

**Live demo:** [bank-rec-frontend.vercel.app](https://bank-rec-frontend.vercel.app)  
**Code walkthrough:** Available on request at `vishalladoiya.work@gmail.com`

FinSync is a bookkeeping and reconciliation platform for finance teams, accountants, and small businesses. It brings bank reconciliation, bill processing, accounting workflows, GST and TDS reporting, and firm workspaces into one application.

## The problem

Matching bank activity to accounting records often means switching between spreadsheets, tracing discrepancies manually, and repeating the same checks. FinSync provides a repeatable workflow to process source documents, review reconciliation results, and prepare accounting follow-up.

## Features

- Upload bank statements and ledger files for reconciliation.
- Process bills and scanned documents through extraction and OCR workflows.
- Run long tasks in the background and check their progress independently.
- Review matched and unresolved transactions, audit information, and generated reports.
- Approve proposed journal entries.
- Manage journals, trial balances, TDS, GST returns, ITC, and payment workflows.
- Work across firm and client workspaces with role-based permissions and approvals.
- Use optional local-model assistance for matching.

## Architecture

### System overview

```mermaid
flowchart LR
    Client[Web client] --> API[Flask API]
    API --> Redis[(Redis<br/>Celery broker and rate-limit store)]
    API --> Storage[(Shared file storage)]
    Redis --> Entry[Entry and OCR workers]
    Redis --> Matcher[Matcher workers]
    Redis --> Service[Service and database workers]
    Redis --> Legacy[Ledger, AI, and report worker]
    Entry --> Storage
    Matcher --> Storage
    Service --> Storage
    Service --> DB[(PostgreSQL)]
    Matcher -. optional assistance .-> Ollama[Ollama]
```

### Reconciliation workflow

```mermaid
sequenceDiagram
    actor User
    participant API as Flask API
    participant Files as Shared file storage
    participant Redis
    participant Entry as Entry workers
    participant Matcher as Matcher workers
    participant Service as Service workers
    participant DB as PostgreSQL

    User->>API: Submit bank and ledger files
    API->>Files: Store uploaded files
    API->>Redis: Schedule processing
    API-->>User: Return run reference
    Redis->>Entry: Extract and normalize documents
    Entry->>Files: Store normalized inputs
    Entry->>Service: Persist reconciliation inputs
    Service->>DB: Save input rows
    Service->>Matcher: Start matching
    Matcher->>Files: Read normalized inputs
    Matcher->>Service: Save match results
    Service->>DB: Persist results and run state
    User->>API: Poll status and read results
    API-->>User: Return progress or results
```

### Component responsibilities

- **Flask API** handles authentication, request validation, workspace access, task submission, and status/result access.
- **Redis and Celery** queue background tasks and provide shared rate-limit state.
- **Entry workers** parse bank and ledger files and run document extraction and OCR workflows.
- **Matcher workers** run exact, fuzzy, memory, optional AI-assisted, and residual matching stages.
- **Service workers** coordinate workflows and own database access and persistence.
- **PostgreSQL** stores application, accounting, and workflow data.
- **Shared file storage** holds uploaded files, normalized inputs, and generated artifacts used across workers.
- **Ollama** can provide optional local-model assistance.

Worker groups consume separate queues so ingestion, matching, service, and report work can be scaled and operated by workload. Files are shared through storage instead of being sent through Redis. The service worker is the only Compose worker with database credentials and PostgreSQL access.

## Design decisions

| Decision | Reason | Trade-off |
| --- | --- | --- |
| Run long work through Celery | Document extraction and reports can outlast a web request | Requires workers and status polling |
| Split workers by workload | Processing stages can be scaled and isolated independently | Adds coordination between queues |
| Share documents through storage | Keeps large file contents out of task messages | Workers need access to the same storage |
| Keep database access in service workers | Centralizes persistence and transaction ownership | Adds a service hop to workflows |
| Make AI assistance optional and local | Matching can use a local model without requiring a hosted model API | Requires local compute and model maintenance |
| Scope firm workflows by role and client | Supports review and delegated accounting work | Permissions must be enforced across workflow operations |

## Security and reliability

- JWT authentication protects account and user-scoped operations.
- Firm and client workspace operations check membership, role, and assignment permissions.
- Uploads are validated before processing.
- Redis-backed rate limits and active reconciliation-run limits help control request volume and concurrency.
- Workers share files through configured storage, and database credentials are restricted to the service worker in the Compose deployment.
- Reconciliation and accounting workflows retain review and audit information.

## Technology stack

| Layer | Technology |
| --- | --- |
| Web application | Vue 3, Pinia, Axios |
| API | Python, Flask |
| Authentication | JWT |
| Background processing | Celery, Redis |
| Application data | PostgreSQL |
| Document processing | Spreadsheet readers, PDF extraction, OCR |
| Optional AI assistance | Ollama |
| Deployment | Docker Compose |

## API capabilities

| Area | Capabilities |
| --- | --- |
| Authentication | Registration, login, email verification, and session management |
| Reconciliation | Upload bank and ledger files, check run status, review results, and manage previous runs |
| Bills and pipelines | Process bills, run bill-to-bank reconciliation, and generate GSTR-1 workflows |
| Accounting | Read journals and trial balances, review TDS, and approve proposed journal entries |
| GST and ITC | Prepare GSTR workflows, inspect ITC state, and manage period approvals |
| Firms and clients | Manage members, client workspaces, assignments, approvals, and audit history |
| Reports | Generate and download reconciliation and accounting reports |

## Project documentation

- [Backend architecture, configuration, and API details](Backend/README.md)
- [Frontend setup and screens](Frontend/README.md)
- [Matcher design notes](Backend/matcher/README.md)
- [Ledger design notes](Backend/ledger/README.md)

## Roadmap

- Release active-run quota when a run completes, fails, or is deleted.
- Add end-to-end monitoring for queue wait time and worker health.
- Expand integration and load coverage for concurrent document processing.
- Evaluate object storage for deployments spanning multiple hosts.
- Add account recovery workflows and improve reviewer feedback.

## Contact

- Email: `vishalladoiya.work@gmail.com`
- LinkedIn: [Vishal Ladoiya](https://www.linkedin.com/in/vishal-ladoiya-13bb45307/)

I’m happy to walk through the architecture and code live.
