from __future__ import annotations

import pytest
from pydantic import ValidationError

from ledger.journal import JournalBuilder
from ledger.utils.helper import _parse_date
from schema import COA, DrCr, EntryLine, JournalEntry


def _bill(direction: str, **amounts: float | str | None) -> dict:
    return {
        "_status": "ok",
        "_direction": direction,
        "vendor_name": "Supplier",
        "buyer_name": "Customer",
        "invoice_number": "INV-1",
        "invoice_date": "2026-01-02",
        "subtotal": 100.0,
        "taxable_amount": 90.0,
        "discount": 10.0,
        "igst_amount": 16.2,
        "grand_total": 106.2,
        **amounts,
    }


def _line_amount(entry: JournalEntry, account_name: str, side: DrCr) -> float:
    return sum(
        line.amount
        for line in entry.lines
        if line.account.name == account_name and line.dr_cr == side
    )


def _assert_balanced(entry: JournalEntry) -> None:
    debit = round(sum(line.amount for line in entry.lines if line.dr_cr == DrCr.DEBIT), 2)
    credit = round(sum(line.amount for line in entry.lines if line.dr_cr == DrCr.CREDIT), 2)
    assert debit == credit


def test_iso_invoice_date_is_not_reinterpreted_as_day_first() -> None:
    assert _parse_date("2026-01-02").isoformat() == "2026-01-02"


def test_discounted_purchase_posts_final_payable_without_reducing_vendor_balance() -> None:
    entry = JournalBuilder(_bill("input")).to_journal_entry()

    assert entry is not None
    assert _line_amount(entry, COA.PURCHASES.name, DrCr.DEBIT) == 100.0
    assert _line_amount(entry, COA.DISCOUNT_RECV.name, DrCr.CREDIT) == 10.0
    assert _line_amount(entry, "Supplier A/c", DrCr.CREDIT) == 106.2
    _assert_balanced(entry)


def test_discounted_sale_posts_final_receivable_and_gross_sales() -> None:
    entry = JournalBuilder(_bill("output")).to_journal_entry()

    assert entry is not None
    assert _line_amount(entry, COA.DISCOUNT_GIVEN.name, DrCr.DEBIT) == 10.0
    assert _line_amount(entry, "Customer A/c", DrCr.DEBIT) == 106.2
    assert _line_amount(entry, COA.SALES.name, DrCr.CREDIT) == 100.0
    _assert_balanced(entry)


@pytest.mark.parametrize(
    ("direction", "return_type", "accounting_return_type", "discount_account", "discount_side"),
    [
        ("input", "credit_note", "purchase_return", COA.DISCOUNT_RECV, DrCr.DEBIT),
        ("output", "credit_note", "sales_return", COA.DISCOUNT_GIVEN, DrCr.CREDIT),
    ],
)
def test_discounted_returns_reverse_discount_and_final_amount(
    direction: str,
    return_type: str,
    accounting_return_type: str,
    discount_account,
    discount_side: DrCr,
) -> None:
    bill = _bill(
        direction,
        return_type=return_type,
        _accounting_return_type=accounting_return_type,
    )
    entry = JournalBuilder(bill).to_journal_entry()

    assert entry is not None
    assert _line_amount(entry, discount_account.name, discount_side) == 10.0
    _assert_balanced(entry)


@pytest.mark.parametrize(
    ("direction", "return_type", "accounting_return_type", "charges_side"),
    [
        ("input", None, None, DrCr.DEBIT),
        ("output", None, None, DrCr.CREDIT),
        ("input", "credit_note", "purchase_return", DrCr.CREDIT),
        ("output", "credit_note", "sales_return", DrCr.DEBIT),
    ],
)
def test_other_charges_balance_for_invoices_and_returns(
    direction: str,
    return_type: str | None,
    accounting_return_type: str | None,
    charges_side: DrCr,
) -> None:
    entry = JournalBuilder(
        _bill(
            direction,
            other_charges=5.0,
            grand_total=111.2,
            return_type=return_type,
            _accounting_return_type=accounting_return_type,
        )
    ).to_journal_entry()

    assert entry is not None
    assert _line_amount(entry, COA.OTHER_CHARGES.name, charges_side) == 5.0
    _assert_balanced(entry)


def test_subtotal_discount_fallback_uses_net_taxable_base() -> None:
    bill = _bill("input", taxable_amount=None)
    entry = JournalBuilder(bill).to_journal_entry()

    assert entry is not None
    assert _line_amount(entry, COA.PURCHASES.name, DrCr.DEBIT) == 100.0
    _assert_balanced(entry)


@pytest.mark.parametrize("direction", ["input", "output"])
def test_negative_round_off_uses_opposite_side(direction: str) -> None:
    entry = JournalBuilder(
        _bill(direction, grand_total=106.1, round_off=-0.1)
    ).to_journal_entry()

    assert entry is not None
    expected_side = DrCr.CREDIT if direction == "input" else DrCr.DEBIT
    assert _line_amount(entry, COA.ROUND_OFF.name, expected_side) == 0.1
    _assert_balanced(entry)


def test_inconsistent_invoice_totals_are_reported_instead_of_hidden_by_round_off() -> None:
    with pytest.raises(ValueError, match="Bill totals do not reconcile"):
        JournalBuilder(_bill("input", grand_total=120.0)).to_journal_entry()


def test_missing_taxable_amount_does_not_ignore_discount_to_match_grand_total() -> None:
    bill = _bill("input", taxable_amount=None, grand_total=116.2)

    with pytest.raises(ValueError, match="Bill totals do not reconcile"):
        JournalBuilder(bill).to_journal_entry()


def test_journal_validation_compares_cents_not_whole_currency_units() -> None:
    with pytest.raises(ValidationError, match="out of balance"):
        JournalEntry(
            lines=[
                EntryLine(COA.CASH, DrCr.DEBIT, 10.0),
                EntryLine(COA.SALES, DrCr.CREDIT, 9.97),
            ]
        )
