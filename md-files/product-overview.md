# FinSync product overview

FinSync is a bookkeeping and reconciliation platform for small businesses, accountants, and finance teams. It brings bills, accounting records, bank statements, GST workflows, and firm collaboration into one workspace.

The product helps users turn source documents and transaction files into organized books, compare those books with bank activity, prepare GST work, and review work with the appropriate people before filing.

## What users can do

- **Reconcile bank activity:** Upload ledger and bank-statement files, follow processing status, and review results, unresolved records, reports, and proposed journal entries.
- **Process bills:** Submit invoice or bill images/PDFs or structured data, inspect extracted information, and use bill records in accounting workflows.
- **Review accounting:** Work with journals, trial balances, TDS, cash-book and creditor-ageing information, and related reports.
- **Prepare tax work:** Generate and review GSTR-1 and GSTR-3B workings, check warnings and reconciliation information, and inspect ITC decisions.
- **Track payments and ITC:** Review likely bill-to-bank payment links, record or confirm links, and follow ITC period and invoice events.
- **Collaborate:** Organize firm and client workspaces, assign access, submit returns for review, and inspect audit history.

Long-running bill, reconciliation, and report work is performed asynchronously. Users can return to a task to inspect its status and result rather than keeping a request open while it runs.

## Business and firm workspaces

A **business profile** represents a business's tax identity and filing settings. It may include a legal name, GSTIN, PAN/TAN, state, registration type, and filing frequency. Users select the relevant profile for business and return workflows.

A **firm workspace** organizes people and the client workspaces they serve. Firm members may be assigned roles and client access. Requests are checked against the actor's membership, role, and relevant client assignment; the active client context determines which client data is being accessed.

| Role | Typical responsibility |
| --- | --- |
| Viewer | View workspace records and status. |
| Preparer | Prepare accounting and tax work and submit it for review. |
| Reviewer | Review submitted returns and approve or return work. |
| Admin | Prepare and approve work and manage firm members and clients. |
| Owner | Admin capabilities plus firm-level ownership/settings controls. |

Available actions are enforced by the backend. In workflows configured for four-eyes review, a preparer cannot approve their own submission.

## Main user journey

1. Register and verify an account.
2. Select or create a business profile and enter the relevant business details.
3. Use a personal workspace or create/join a firm, then select or assign the appropriate client workspace.
4. Upload bills or accounting files and review the processed records.
5. Upload a bank statement and reconcile it against the ledger; review suggestions and unresolved items.
6. Prepare the required tax work and, where applicable, submit it to a reviewer.
7. Review reports, payment links, ITC events, and audit history for follow-up.

For detailed step-by-step flows, see [typical workflows](workflows.md).

## Product boundary

The browser client presents the screens and calls the backend API. The frontend source is maintained separately from the backend repository; its structure and integration boundary are described in [frontend overview](frontend-overview.md). See the [backend overview](backend-overview.md) for processing and persistence responsibilities.
