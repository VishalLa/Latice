# Ledger and GST Domain Modules

`ledger/` contains the accounting and GST calculation code used by FinSync. It
is a domain package: database access, user scoping, Celery tasks, and report
file generation are handled by `service/`, `api/`, and `service/reports/`.

The package covers two related flows:

1. **Books:** convert normalized bills and opening balances to journal
   entries, apply TDS where applicable, post to an in-memory general ledger,
   then calculate accounting summaries.
2. **GST returns:** prepare GSTR-1, reconcile purchase books against GSTR-2B,
   calculate GSTR-3B and its ITC decisions, and optionally persist those
   decisions through the service layer.

The accounting pipeline does not automatically run every GST return builder.
`build_complete_ledger()` builds the books and TDS reports. The service
orchestrator calls the GSTR builders separately when generating a return.

## Book generation flow

```text
normalized bill dictionaries ──► JournalBuilder ──► purchase-side TDS
                                                       │
opening entries ──────────────────────────────────────┤
                                                       ▼
                                               LedgerBuilder / GeneralLedger
                                                       │
                   ┌───────────────────────────────────┼─────────────────────┐
                   ▼                                   ▼                     ▼
             trial balance                       GST summary          cash book / ageing
                   │
                   └──────────────► TDS register / Form 26Q / closing balances
```

Opening balances and manual entries are loaded separately, then posted with
the transaction entries. Optional year-end closing entries are posted before
the final summaries are calculated.

## Main modules

| Module | Purpose |
| --- | --- |
| `journal.py` | `JournalBuilder` converts normalized bills and manual vouchers into balanced double-entry journal entries. It also builds GST settlement and year-end closing entries. |
| `tds.py` | `TDSEngine` detects TDS sections, tracks deductee thresholds, adjusts payable entries, and creates TDS registers, deposits, and Form 26Q data. |
| `general_ledger_class.py` | `GeneralLedger` posts journal lines to in-memory accounts and builds account particulars. |
| `ledger.py` | `LedgerBuilder` posts opening and transaction entries and calculates trial balance, GST summary, cash book, and creditor ageing. `build_ledger()` is the lighter wrapper. |
| `opening_balances.py` | Reads opening balance and manual journal data from JSON and resolves account names against the chart of accounts. |
| `business_profile.py` | Validates and normalizes legal name, GSTIN, PAN, TAN, state, registration, filing frequency, and turnover settings. Persistence and default-profile ownership live in `service/firm_service/profile_service.py`. |
| `firm_rules.py` | Pure rules for firm roles and permissions, client readiness, statutory due dates, approval transitions, snapshot hashes, and audit-chain verification. Database workflows live in `service/firm_service/firm_service.py`. |
| `payments.py` | Suggests bill-to-bank payment links from normalized bill and transaction data. Persistence and confirmation live in `service/payment_service.py`. |
| `gstr/` | GST return builders, GSTR-2B reconciliation, and pure ITC event-state helpers. |
| `utils/` | Shared GST state, identity, date, amount, and account helper functions. |

## GST return modules

The GST code is grouped under `ledger/gstr/`:

- **`gstr/gstr1.py` — `GSTR1Builder`:** builds outward-supply tables from
  output bills, including B2B, B2C large, credit/debit notes, nil/exempt
  supplies, HSN summary, totals, reconciliation checks, and exceptions.
- **`gstr/gstr1_json.py`:** formats and validates the GSTR-1 JSON payload.
- **`gstr/gstr2b.py` — `GSTR2BReconciler`:** parses a GSTR-2B payload and
  reconciles supplier documents with purchase bills. It classifies eligibility,
  prior claims, probable matches, mismatches, and claim deadlines.
- **`gstr/gstr3b.py` — `GSTR3BBuilder`:** combines outward supplies, inward
  bills, optional GSTR-2B reconciliation, and options into GSTR-3B tables,
  ITC decisions, payment workings, and review warnings.
- **`gstr/itc_ledger.py`:** pure helpers for aggregating claim, reversal,
  reclaim, and disallow events; it does not access the database.

`service/run_pipelines.py` owns the end-to-end GSTR-1/GSTR-3B orchestration.
It loads user bills and profile data, passes normalized inputs to these pure
builders, then asks `service/ledger_service/itc_service.py` to save ITC events
when a GSTR-3B period is committed. The service also uses
`service/payment_service.py` payment links as evidence for Rule 37 calculations.

## Book pipeline API

Use `build_complete_ledger()` when you need the complete accounting result:

```python
from datetime import date
from ledger import build_complete_ledger

result = build_complete_ledger(
    bills=bills,
    opening_balances_json="opening_balances.json",  # optional
    as_on_date=date(2026, 3, 31),
    period_label="FY 2025-26",
    financial_year="2025-26",
    deductor_tan="DELX12345Y",                    # optional
    deductor_name="Example Traders",              # optional
    close_books_on=date(2026, 3, 31),              # omit to skip closing
)

trial_balance = result["trial_balance"]
gst_summary = result["gst_summary"]
tds_register = result["tds_register"]
quarterly_returns = result["form_26q"]
```

The result also includes the `GeneralLedger`, posted entries, cash book,
creditor ageing, TDS warnings and pending deposits, closing result, and
closing balances formatted for a later opening-balance import.

For a ledger without the full TDS and summary orchestration:

```python
from ledger import build_ledger

general_ledger, entries, closing_result = build_ledger(bills=bills)
```

`build_ledger()` accepts `opening_balances` as `JournalEntry` objects. Its
`_prebuilt_entries` parameter is an internal hook used after TDS processing.

## Data contracts and ownership

| Stage | Input | Output / owner |
| --- | --- | --- |
| Bill normalization | OCR or API bill data | normalized dictionaries; `service/run_pipelines.py` |
| Journalizing | normalized bills | balanced `JournalEntry` objects; `JournalBuilder` |
| TDS | purchase-side journal entries and deductee data | adjusted entries, `TDSEntry`, warnings; `TDSEngine` |
| Posting | opening and transaction entries | `GeneralLedger`; `LedgerBuilder` |
| Accounting summaries | posted ledger | `TrialBalance`, `GSTSummary`, cash book, ageing; `LedgerBuilder` |
| GST return preparation | outward/inward bills and optional GSTR-2B | GSTR-1/GSTR-3B data and ITC decisions; `ledger/gstr/` |
| Persistence and export | return data and ITC decisions | SQLAlchemy records and XLSX files; `service/` |

The ledger package requires the project `schema/` package and Python 3.10 or
newer. Run project commands from `Backend/` so imports such as `ledger.gstr`
and `schema` resolve from the application root.
