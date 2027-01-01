# FinSync API reference

This page summarizes the backend's public HTTP routes and common asynchronous workflows. The live application is available at [bank-rec-frontend.vercel.app](https://bank-rec-frontend.vercel.app). For product, architecture, configuration, and setup documentation, start at the [main README](README.md).

Protected routes require `Authorization: Bearer <token>`. Registration, login, and email verification are public.

## Routes

| Area | Routes | Notes |
| --- | --- | --- |
| Authentication | `POST /auth/register`, `POST /auth/login`, `GET /auth/verify-email?token=...`, `POST /auth/logout`, `GET /auth/me`, `DELETE /auth/delete` | An unverified user receives a verification link on login and cannot obtain a JWT until verified. Registration requires `password`, `first_name`, `phone_no`, and `email`. |
| Reconciliation | `POST /api/bank-rec/reconciliation` | Multipart upload with `ledger_file` and `bank_file`; both must be CSV or XLSX. Returns a Celery task ID. |
| Reconciliation status/results | `GET /api/bank-rec/reconciliation/<run_id>/status`, `GET /api/bank-rec/reconciliation/<run_id>` | Poll task state, then read persisted reconciliation results. |
| Saved reconciliation runs | `GET /api/bank-rec/previous/runs/<user_id>`, `GET /api/bank-rec/previous/runs/<user_id>/<run_id>`, `DELETE /api/bank-rec/previous/runs/<user_id>/<run_id>` | JWT identity must match `user_id`. Deletion removes the run's reconciliation rows and stored input/report files; posted journal entries are retained but detached from the deleted run. Processing runs cannot be deleted. |
| Reconciliation follow-up | `POST /api/bank-rec/reconciliation/<run_id>/report`, `POST /api/bank-rec/reconciliation/<run_id>/journal-entries/approve` | Queue a run report or approve a non-empty `entries` list. |
| Bills | `POST /api/pipeline/bills`, `GET /api/pipeline/bills/<bill_id>/status` | Submit multipart `file` (`png`, `jpg`, `jpeg`, or `pdf`) or multipart `raw_data` JSON. `direction` is `input` or `output`. |
| Bill-to-bank full run | `POST /api/pipeline/fullrun`, `GET /api/pipeline/tasks/<task_id>` | Upload bill files and a bank statement together. The worker extracts and stores the bills, builds their bank-facing ledger rows, then runs reconciliation. |
| GSTR-1 pipeline | `POST /api/pipeline/gstr1`, `GET /api/pipeline/tasks/<task_id>` | Requires `period_label`, `period_start`, and `period_end`. |
| Business profiles | `GET/POST /api/profile`, `GET /api/profile/default`, `GET/PUT/PATCH/DELETE /api/profile/<profile_id>` | Stores legal name, GSTIN/PAN/TAN, filing settings, and turnover flags. |
| Firms and clients | `/api/firms` and `/api/clients` | Manage firms, members, client workspaces, staff assignments, filing readiness, approvals, and audit history. |
| ITC ledger | `/api/itc/summary`, `/api/itc/periods`, `/api/itc/invoices`, `/api/itc/events` | Read committed ITC periods and invoice state, inspect event history, reset an invoice, or uncommit a period. |
| Payments | `/api/payments`, `/api/payments/suggest`, `/api/payments/confirm`, `/api/payments/manual`, `/api/payments/auto-link` | Suggest bill-to-bank links, confirm or record payments, and list/delete recorded links. |
| Ledger | `GET /api/ledger/trial-balance?as_on=YYYY-MM-DD`, `GET /api/ledger/journal`, `GET /api/ledger/tds` | Read the user's trial balance, journal entries, or TDS register. |
| Reports | `POST /api/reports/{bank-reconciliation,gstr1,journal,ledger,tds}` | Queues an Excel report. Use `GET /api/reports/tasks/<task_id>` to poll and `GET /api/reports/tasks/<task_id>/download` to download it. |

### Report request fields

| Endpoint | Required JSON fields |
| --- | --- |
| `/api/reports/bank-reconciliation` | `run_id` |
| `/api/reports/gstr1` | `period_label` |
| `/api/reports/journal` | `date_from`, `date_to` (`YYYY-MM-DD`) |
| `/api/reports/ledger` | `as_on` (`YYYY-MM-DD`) |
| `/api/reports/tds` | `period_start`, `period_end` (`YYYY-MM-DD`) |

### Firms, clients, and approvals

Firm routes include `POST/GET /api/firms`, `/<firm_id>/members`, and `/<firm_id>/clients`; nested routes manage roles, assignments, archival, readiness dashboards, and audit verification. Under `/api/clients/<client_id>/approvals`, returns can be submitted, approved or rejected, and reopened for correction. Approvals cover GSTR-1 and GSTR-3B. When four-eyes review is enabled, the preparer cannot approve their own return.

For firm-managed data, set `X-Client-Id` to the client workspace ID on the request. `client_id` can also be supplied as a query parameter on routes that support it. The API resolves the actor's firm membership and role before forwarding the request to the service layer.

## Bill-to-bank full run

`POST /api/pipeline/fullrun` is a multipart endpoint for the end-to-end flow. Send one or more bill files under `bill_files` and a CSV or XLSX statement under `bank_statement` (the aliases `bills` and `bank_file` are also accepted). Bill files may be `png`, `jpg`, `jpeg`, or `pdf`.

```bash
curl -X POST http://localhost:8000/api/pipeline/fullrun \
  -H "Authorization: Bearer <token>" \
  -F "bill_files=@purchase-invoice.jpg" \
  -F "bill_files=@paid-expense.pdf" \
  -F "bank_statement=@statement.xlsx"
```

The response is `202 Accepted` and includes `task_id`, `run_id`, and a `status_url`. Poll `GET /api/pipeline/tasks/<task_id>` until it succeeds. The completed result includes each bill's processing result, the count of bank-reconcilable ledger rows created from its persisted journal entries, and the normal reconciliation summary/report links. Only bills with a Cash or Bank journal posting produce rows that can be matched to the statement.

## Asynchronous processing

Celery uses Redis for both broker and result backend. Worker apps are declared with their domain packages:

- `entry_point.celery_app`: file parsing and handoff to the service.
- `matcher.celery_app`: reconciliation and handoff to the service.
- `service.celery_app`: database persistence, synchronous API RPC, bills, reports, and full-run workflows.
- `ledger.celery_app`: reserved for ledger-specific worker tasks; ledger calculation modules are imported by `service`, while database-dependent return, ITC, firm, and payment operations remain in `service`.

Only the service worker receives PostgreSQL credentials. The API uses Celery result RPC for database-backed operations, and workers share the same Redis and storage volume. See [system design](md-files/system-design.md) for queue ownership and the [configuration guide](md-files/config.md) for local worker commands.
