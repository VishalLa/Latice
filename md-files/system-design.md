# FinSync system design

FinSync uses a browser client and Flask API, with asynchronous work handled by Celery workers coordinated through Redis. PostgreSQL stores structured application data. Shared file storage holds uploads, normalized inputs, and generated artifacts that workers need to access.

## High-level component view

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

The diagram shows logical responsibilities, not a deployment topology requirement. In the Compose deployment, `entry_point.queue` and `ocr.queue` are consumed by the entry worker; `matcher.queue` by the matcher worker; `service.queue` and `db_storage.queue` by the service worker; and `ledger.queue`, `ai.queue`, and `report.queue` by the legacy worker. The `tasks.*` task prefix is routed to `service.queue`.

The `ledger/` package contains domain capabilities and is not the database-owning service. Some retained `ledger.queue` tasks run on the legacy worker; service workflows also use ledger-domain functionality. The service worker owns normal application persistence in the Compose layout; matcher code also defines SQLAlchemy-backed memory adapters for learned patterns when that memory feature is configured.

## Lower-level module designs

These diagrams follow the current package/task boundaries. They show the main paths and handoffs, not every helper function or every optional branch.

### Entry-point design

The entry-point worker extracts bank and ledger inputs concurrently. The chord callback writes metadata and queues persistence only after both extraction tasks finish. Bill OCR is a related ingestion path that produces parsed bill data for service workflows.

```mermaid
flowchart TD
    EntryTask["entry.process_run"] --> Parallel{"Run ledger and bank extraction in parallel"}

    subgraph LedgerInput["Ledger input"]
        LedgerFile["Uploaded ledger file"] --> LedgerLoader["ledger_loader"]
        LedgerLoader --> LedgerRecords["Normalized LedgerFormat records"]
        LedgerRecords --> LedgerJSON["norm/ledger.json"]
    end

    subgraph BankInput["Bank input"]
        BankFile["Uploaded bank statement"] --> BankLoader["bank_loader"]
        BankLoader --> BankRecords["Normalized BankStatement records"]
        BankRecords --> BankJSON["norm/bank.json"]
    end

    Parallel --> LedgerLoader
    Parallel --> BankLoader
    LedgerJSON --> Chord["Chord callback<br/>persist_extracted_inputs"]
    BankJSON --> Chord
    Chord --> Metadata["Write normalized metadata and warnings"]
    Metadata --> PersistMsg["DBPersistInputsMsg"]
    PersistMsg --> DBQueue["db.store_inputs<br/>db_storage.queue"]

    BillFile["Bill image or PDF"] --> BillOCR["OCR engine"]
    BillOCR --> BillParser["Bill parser"]
    BillParser --> BillData["Parsed bill fields"]
    BillData --> BillService["Bill/service workflow"]
```

Parsing warnings and source references are retained with the normalized files/metadata. The bill OCR route is shown as a separate path from reconciliation file extraction.

### Matcher design

`matcher.reconcile` receives normalized records after the service worker has persisted the reconciliation inputs.

```mermaid
flowchart TD
    Inputs["Normalized ledger and bank records"] --> Side["Same-side/orientation detection"]
    Side --> Exact["Exact matching"]
    Exact --> Fuzzy["Fuzzy and relationship matching"]
    Fuzzy --> Memory{"Memory store available<br/>and records remain?"}
    Memory -->|Yes| MemoryMatch["Memory matching"]
    Memory -->|No| AISelect["AI matching enabled?"]
    MemoryMatch --> AISelect
    AISelect -->|Yes| AI["Optional AI matcher"]
    AISelect -->|No| Residual["Residual reconciliation<br/>timing/split candidates and review drafts"]
    AI --> Residual["Residual reconciliation<br/>timing/split candidates and review drafts"]
    Residual --> Confidence["Annotate confidence and summarize quality"]
    Confidence --> Result["Write matcher_result.json"]
    Result --> Save["service.save_results"]
    Confidence -. update learned patterns .-> MemoryStore[("SQLAlchemy memory models<br/>when configured")]
```

The exact and fuzzy stages run first. Memory and AI stages can be skipped; remaining records are sent to residual reconciliation when enabled. The result includes resolved matches, remaining items, warnings, and review candidates.

### Ledger domain design

The ledger package contains domain builders and rules, rather than a standalone database-owning service. Service workflows provide persisted inputs and own database transactions.

```mermaid
flowchart LR
    Bills["Bills"] --> Journal["JournalBuilder"]
    Opening["Opening balances"] --> Build["LedgerBuilder"]
    Journal --> TDS["TDS engine<br/>purchase-side entries"]
    TDS --> Build
    Build --> GL["GeneralLedger"]
    GL --> Reports["Journal, trial balance,<br/>GST summary, cash book,<br/>creditor ageing"]

    Outward["Outward bills"] --> GSTR1["GSTR-1 builder"]
    Inward["Inward bills"] --> GSTR2B["GSTR-2B reconciler"]
    GSTR1 --> GSTR3B["GSTR-3B builder"]
    GSTR2B --> GSTR3B
    GSTR3B --> ITC["ITC decisions and period events"]
    GSTR3B --> Review["Return review workflow"]

    Bills --> Payments["Payment suggestions and links"]
    BankRows["Bank statement rows"] --> Payments
    Profile["Business profile"] -. tax and filing context .-> GSTR1
    Profile -. tax and filing context .-> GSTR3B
    FirmRules["Firm roles, approvals,<br/>and audit rules"] -. review policy .-> Review
```

The accounting path builds journal entries, applies applicable TDS processing, and derives ledger views. GST return builders, ITC tracking, payment linking, business profiles, and firm rules are related domain capabilities invoked by their service workflows.

### Task and service design

Task names are routed by prefix. Reconciliation follows the staged chain below; other service tasks handle bill, full-run, return, and report workflows. Database-backed service work stays on the service worker.

```mermaid
flowchart TD
    Client["Browser client"] --> API["Flask API"]

    API -->|service.api_call / RPC| ServiceQueue["service.queue"]
    ServiceQueue --> ServiceWorker["Service worker"]
    ServiceWorker --> Services["User, firm, profile,<br/>ledger, tax, payment services"]
    Services --> DB[(PostgreSQL)]
    ServiceWorker --> RPCResult["Celery RPC result"]
    RPCResult --> API

    API -->|uploads and task reference| SharedFiles[(Shared file storage)]
    API -->|entry.process_run| EntryQueue["entry_point.queue"]
    EntryQueue --> EntryWorker["Entry worker"]
    EntryWorker -->|parallel extract tasks + chord callback| Extract["Extract ledger and bank<br/>write normalized JSON"]
    Extract -->|db.store_inputs| DBQueue["db_storage.queue"]
    DBQueue --> ServiceWorker
    ServiceWorker -->|persist inputs, then matcher.run| MatcherQueue["matcher.queue"]
    MatcherQueue --> MatcherWorker["Matcher worker"]
    MatcherWorker -->|write result JSON, service.save_results| ServiceQueue
    MatcherWorker -. optional match-memory read/write .-> DB
    ServiceWorker -->|build report, db.store_results| DBQueue
    ServiceWorker -->|persist results and final run status| DB

    API -->|bill / full-run / GST / report tasks| WorkflowTasks["service and legacy task families"]
    WorkflowTasks --> ServiceWorker
    WorkflowTasks --> Legacy["Legacy worker<br/>AI, ledger, report queues"]
    EntryWorker --> SharedFiles
    MatcherWorker --> SharedFiles
    ServiceWorker --> SharedFiles
    Legacy --> SharedFiles
```

The task status/result path and the persisted reconciliation run state are distinct: Redis coordinates Celery work, while service tasks persist application records in PostgreSQL. The matcher also has optional SQLAlchemy-backed memory paths for learned match/account patterns. Cancellation checks, message validation, and bounded retries are applied by the relevant task handlers.

## Database model ER diagram

The diagram lists every SQLAlchemy model table currently declared under `database/tables/`. It shows primary/foreign-key fields and FK relationships; non-FK audit actor/client identifiers and other scalar attributes are omitted for readability. Optional foreign keys are nullable in the model.

```mermaid
erDiagram
    USER {
        string id PK
    }
    REVOKED_TOKEN {
        string jti PK
    }

    RECONCILIATION_RUN {
        string id PK
        string user_id FK
    }
    LEDGER_FORMAT {
        int id PK
        string run_id FK
    }
    BANK_STATEMENT {
        int id PK
        string run_id FK
    }
    MATCH_RESULT {
        int id PK
        string run_id FK
        int ledger_format_id FK
        int bank_statement_id FK
    }
    IGNORED_METADATA_RECORD {
        int id PK
        string run_id FK
    }
    MATCH_PATTERN {
        int id PK
        string user_id FK
        string business_profile_id FK
    }
    AUDIT_INVESTIGATION_ITEM {
        int id PK
        string run_id FK
    }

    BUSINESS_PROFILE {
        string id PK
        string user_id FK
    }
    BILL {
        string id PK
        string user_id FK
        string business_profile_id FK
    }
    JOURNAL_ENTRY {
        int id PK
        string user_id FK
        string bill_id FK
        string source_reconciliation_run_id FK
    }
    JOURNAL_LINE {
        int id PK
        int journal_entry_id FK
    }
    TDS_ENTRY {
        int id PK
        string user_id FK
        int journal_entry_id FK
    }
    TDS_AGGREGATE {
        int id PK
        string user_id FK
    }
    GSTR1_RECORD {
        int id PK
        string user_id FK
    }
    ITC_EVENT {
        string id PK
        string user_id FK
        string bill_id FK
    }
    ITC_PERIOD {
        string id PK
        string user_id FK
    }
    BILL_PAYMENT {
        string id PK
        string user_id FK
        string bill_id FK
        int bank_statement_id FK
    }
    JOURNAL_ACCOUNT_MEMORY {
        int id PK
        string user_id FK
    }

    FIRM {
        string id PK
        string owner_user_id FK
    }
    FIRM_MEMBER {
        string id PK
        string firm_id FK
        string user_id FK
    }
    FIRM_CLIENT {
        string id PK
        string firm_id FK
        string client_user_id FK
    }
    CLIENT_ACCESS {
        string id PK
        string firm_id FK
        string client_user_id FK
        string member_user_id FK
    }
    APPROVAL {
        string id PK
        string firm_id FK
        string client_user_id FK
    }
    AUDIT_LOG {
        string id PK
        string firm_id FK
    }

    FISCAL_PERIOD {
        string id PK
    }
    PERIOD_ACCOUNT_BALANCE {
        string id PK
        string period_id FK
    }
    PERIOD_GST_POSITION {
        string id PK
        string period_id FK
    }
    PERIOD_TDS_POSITION {
        string id PK
        string period_id FK
    }

    USER o|--o{ RECONCILIATION_RUN : owns
    RECONCILIATION_RUN o|--o{ LEDGER_FORMAT : contains
    RECONCILIATION_RUN o|--o{ BANK_STATEMENT : contains
    RECONCILIATION_RUN ||--o{ MATCH_RESULT : records
    LEDGER_FORMAT o|--o{ MATCH_RESULT : referenced_by
    BANK_STATEMENT o|--o{ MATCH_RESULT : referenced_by
    RECONCILIATION_RUN o|--o{ IGNORED_METADATA_RECORD : records
    RECONCILIATION_RUN o|--o{ AUDIT_INVESTIGATION_ITEM : records
    USER o|--o{ MATCH_PATTERN : learns
    BUSINESS_PROFILE o|--o{ MATCH_PATTERN : scopes

    USER ||--o{ BUSINESS_PROFILE : owns
    USER ||--o{ BILL : owns
    BUSINESS_PROFILE o|--o{ BILL : contextualizes
    USER ||--o{ JOURNAL_ENTRY : owns
    BILL o|--o{ JOURNAL_ENTRY : sources
    RECONCILIATION_RUN o|--o{ JOURNAL_ENTRY : originates
    JOURNAL_ENTRY ||--o{ JOURNAL_LINE : contains
    USER ||--o{ TDS_ENTRY : owns
    JOURNAL_ENTRY o|--o{ TDS_ENTRY : informs
    USER ||--o{ TDS_AGGREGATE : aggregates
    USER ||--o{ GSTR1_RECORD : owns
    USER ||--o{ ITC_EVENT : owns
    BILL o|--o{ ITC_EVENT : references
    USER ||--o{ ITC_PERIOD : commits
    USER ||--o{ BILL_PAYMENT : records
    BILL ||--o{ BILL_PAYMENT : links
    BANK_STATEMENT o|--o{ BILL_PAYMENT : supports
    USER ||--o{ JOURNAL_ACCOUNT_MEMORY : learns

    USER ||--o{ FIRM : owns
    FIRM ||--o{ FIRM_MEMBER : includes
    USER ||--o{ FIRM_MEMBER : joins
    FIRM ||--o{ FIRM_CLIENT : manages
    USER ||--o{ FIRM_CLIENT : is_client
    FIRM ||--o{ CLIENT_ACCESS : grants
    USER ||--o{ CLIENT_ACCESS : client
    USER ||--o{ CLIENT_ACCESS : assigned_member
    FIRM ||--o{ APPROVAL : tracks
    USER ||--o{ APPROVAL : client_approval
    FIRM ||--o{ AUDIT_LOG : records

    FISCAL_PERIOD ||--o{ PERIOD_ACCOUNT_BALANCE : summarizes
    FISCAL_PERIOD ||--o| PERIOD_GST_POSITION : summarizes
    FISCAL_PERIOD ||--o| PERIOD_TDS_POSITION : summarizes
```

`AUDIT_LOG.actor_user_id`/`client_user_id` and the firm-client `created_by` field are stored identifiers rather than declared foreign keys. `REVOKED_TOKEN` is standalone. Fiscal-period models currently have no user foreign key.

## Reconciliation request flow

1. The user selects a business/client context and submits a request from the browser client.
2. The API authenticates the user, validates the request, checks workspace access, stores uploads in shared file storage, and queues work.
3. An entry-point worker reads the uploaded files, normalizes the records, and schedules the next stages.
4. A service task persists normalized inputs before matching begins.
5. A matcher worker processes the normalized records and hands its result to a service task.
6. Service tasks persist results and run status; the client retrieves status/results through the API.

Task messages generally include user/run identifiers and references to files, rather than large file contents. All participating workers need access to the configured shared storage.

## Component responsibilities

| Component | Responsibility |
| --- | --- |
| Browser client | Presents product workflows, manages client-side session/view state, and calls the API. |
| API | Authenticates, validates, enforces workspace access, handles interactive reads/actions, and accepts background work. |
| Entry-point worker | Parses bank/ledger files and performs bill/document OCR work. |
| Matcher worker | Processes normalized reconciliation inputs and emits result references. |
| Service worker and tasks | Coordinate workflows, handle database-backed service calls, and persist inputs, results, and status. |
| Ledger package | Provides accounting and tax domain capabilities used by workflows. |
| Redis | Coordinates task queues/results and selected shared operational state. |
| PostgreSQL | Stores user, workspace, accounting, and workflow data. |
| Shared file storage | Holds uploads and generated files used by the API and workers. |
| Legacy worker | Consumes retained AI, ledger, and report queues. |
| Optional Ollama service | Provides local-model assistance in selected workflows. |

## Design characteristics

- **Separate interactive and long-running work:** document processing, reconciliation, and reports do not need to hold a browser request open.
- **Shared file storage:** workers pass references to files instead of large file bodies in task messages.
- **Centralized database ownership:** service workflows perform database-backed persistence.
- **Workspace-scoped access:** API operations enforce identity, role, and client context as applicable.
- **Optional model assistance:** configured local assistance can support selected workflows without defining the overall architecture.

For environment variables and deployment setup, see [configuration and setup](config.md). The [main README](../README.md) provides the documentation index and a compact architecture entry point.
