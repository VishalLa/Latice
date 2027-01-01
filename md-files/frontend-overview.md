# FinSync frontend overview

The FinSync browser application is a Vue 3 single-page app using Vue Router for navigation, Pinia for shared client-side state, and Axios for HTTP communication. The frontend is maintained and deployed separately from the backend repository; this page documents its product-level structure and integration boundary without implying that its source lives alongside the backend.

## Main areas

- **Authentication and account:** sign-in and account-related views.
- **Reconciliation:** upload bank and ledger inputs, follow runs, review results, and access reports.
- **Accounting:** bills, journals, trial balances, and TDS.
- **Tax workflows:** GSTR-1, GSTR-3B, ITC, and return approvals.
- **Payments:** review suggestions and recorded payment links.
- **Firm work:** business profiles, firm/client management, assignments, and audit history.

## Client-side structure

| Area | Role |
| --- | --- |
| `src/views/` | Route-level screens for product workflows. |
| `src/components/` | Reusable interface elements, including grids, dialogs, upload controls, and review panels. |
| `src/stores/` | Shared authentication, workspace, and workflow state. |
| `src/api/` | API client setup and grouped backend calls. |
| `src/composables/` | Reusable UI behavior, including permission-aware behavior. |
| `src/utils/` | Shared formatting, validation, and presentation helpers. |

These paths describe the separately maintained frontend project.

## API boundary and interaction

1. The router selects a screen based on the current route and session state.
2. Screens use stores and API modules to load or update workflow data.
3. The API client includes authenticated context and, where relevant, the selected client workspace.
4. For longer-running work, the screen displays task progress and retrieves the result after the backend completes processing.
5. Shared components present records, warnings, actions, and review states consistently.

The frontend may hide or disable actions based on the user's role, but the backend remains authoritative for permissions and data access.

## Configuration and setup

The client needs the backend API base URL. Phone-based bill scanning also needs a public HTTPS origin for the frontend; camera access is restricted to HTTPS or localhost. See [configuration and setup](config.md) for the frontend environment variables, local CORS setup, and integration notes.
