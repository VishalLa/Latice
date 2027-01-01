# Typical FinSync workflows

These flows show how the product's user-facing areas and backend processing fit together. They describe the sequence at a high level, without detailing internal calculation or matching rules.

## Set up a workspace

1. A user registers and verifies an account.
2. The user creates or selects a business profile for the business's tax identity and filing settings.
3. The user works in a personal workspace or creates/joins a firm.
4. Firm members receive roles and, when needed, assignments to client workspaces.

## Reconcile bank activity

1. The user selects a workspace and submits a bank statement and ledger file from the browser client.
2. The API validates the request, saves the uploads to shared storage, and queues a run.
3. The entry-point worker reads and normalizes the files, then hands off normalized data for persistence and matching.
4. The service worker persists run inputs; the matcher worker processes the normalized records and hands its result back to service tasks.
5. The client checks run status and displays the saved reconciliation results and available reports for review.

This flow uses Redis/Celery for task coordination. Workers exchange task references and shared-storage paths rather than transporting uploaded files in task messages.

## Process bills and review accounting records

1. The user submits bill documents or structured bill information.
2. Background entry/OCR and service workflows extract, normalize, and save the resulting records.
3. Accounting services and ledger domain capabilities use the available bill data for journals and related reports.
4. The user inspects generated records and any available warnings in the relevant screens.

## Prepare and review a return

1. The user selects the business profile and reporting period.
2. The user prepares the relevant GST workflow and reviews available information and checks.
3. In a firm workflow, the preparer submits the work for review.
4. A reviewer approves or returns the work according to the firm's permissions and process.
5. The client can inspect the resulting status and related ITC or audit information.

## Follow a background task

1. The user starts an operation that can take longer than a normal API request.
2. The backend returns a task reference while workers process the request.
3. The user can navigate away and revisit the operation to check its status.
4. After processing completes, the application displays the result or makes a generated artifact available.

For system components and queue ownership, see [system design](system-design.md) and [backend overview](backend-overview.md). To run the application, see [configuration and setup](config.md).
