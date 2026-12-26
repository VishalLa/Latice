from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from database import (
    BankStatementModel,
    BillModel,
    BillPaymentModel,
    DatabaseManager,
    ReconciliationRunModel,
    TDSEntryModel,
)
from ledger import _parse_day
from ledger.payments import suggest_payments

from .utils.helper import _fail, _to_date

_PAYMENT_TOLERANCE = 1.0


class PaymentService:
    """Manage payment evidence linked to a user's purchase bills.

    Suggestions compare processed purchase bills with unlinked bank debits.
    Confirmed links are stored as ``BillPaymentModel`` rows and are scoped to
    the owner of both the bill and, when supplied, the bank statement row.
    """

    def __init__(self, db_manager: DatabaseManager) -> None:
        """Create the service with the shared database manager."""
        self.db_manager = db_manager
        
    
    @staticmethod
    def _payment_dict(payment: BillPaymentModel) -> Dict[str, Any]:
        """Serialize a payment link for service/API responses."""
        return {
            "id": payment.id,
            "bill_id": payment.bill_id,
            "bank_statement_id": payment.bank_statement_id,
            "amount": payment.amount,
            "paid_date": payment.paid_date.isoformat() if payment.paid_date else None,
            "source": payment.source,
            "confidence": payment.confidence,
            "narration": payment.narration,
            "note": payment.note,
        }

    @staticmethod
    def _dedupe_key(row: BankStatementModel) -> tuple:
        """Build a transaction identity used to collapse duplicate reconciliation rows."""
        return (
            row.date,
            round(float(row.debit), 2),
            (row.narration or "").strip().upper(),
            (row.txn_id or "").strip(),
        )

    @staticmethod
    def _open_bills(
        session: Session,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        """Return processed purchase bills with totals and any linked TDS."""
        bills = session.query(BillModel).filter(
            BillModel.user_id == user_id,
            BillModel.direction == "input",
            BillModel.status == "processed",
        ).all()

        tds_by_invoice: Dict[tuple, float] = defaultdict(float)
        tds_entries = session.query(TDSEntryModel).filter(
            TDSEntryModel.user_id == user_id
        ).all()
        for entry in tds_entries:
            key = (
                (entry.invoice_number or "").strip().upper(),
                (entry.deductee_name or "").strip().upper(),
            )
            tds_by_invoice[key] += float(entry.tds_amount)

        results = []
        for bill in bills:
            raw = bill.raw_extracted_data or {}
            total = float(raw.get("grand_total") or 0)
            if total <= 0:
                continue

            number = str(raw.get("invoice_number") or bill.invoice_number or "")
            vendor = str(raw.get("vendor_name") or "")
            results.append({
                "bill_id": bill.id,
                "vendor": vendor,
                "number": number,
                "total": round(total, 2),
                "date": _parse_day(raw.get("invoice_date")) or bill.bill_date,
                "tds": round(
                    tds_by_invoice.get(
                        (number.strip().upper(), vendor.strip().upper()),
                        0.0,
                    ),
                    2,
                ) or None,
            })
        return results

    @staticmethod
    def _paid_by_bill(
        session: Session,
        user_id: str,
    ) -> Dict[str, float]:
        """Sum all recorded payments for each bill belonging to the user."""
        amounts: Dict[str, float] = defaultdict(float)
        payments = session.query(BillPaymentModel).filter(
            BillPaymentModel.user_id == user_id
        ).all()
        for payment in payments:
            amounts[payment.bill_id] += float(payment.amount)
        return dict(amounts)
    
    @staticmethod
    def _user_bank_debits(
        session: Session,
        user_id: str,
        date_from: Optional[date],
        date_to: Optional[date],
    ) -> List[BankStatementModel]:
        """Load one copy of each user's bank debit across reconciliation runs."""
        query = session.query(BankStatementModel).join(
            ReconciliationRunModel,
            BankStatementModel.run_id == ReconciliationRunModel.id,
        ).filter(
            ReconciliationRunModel.user_id == user_id,
            BankStatementModel.debit > 0,
            BankStatementModel.date.isnot(None),
        )
        if date_from:
            query = query.filter(BankStatementModel.date >= date_from)
        if date_to:
            query = query.filter(BankStatementModel.date <= date_to)

        rows = query.order_by(BankStatementModel.id).all()
        grouped: Dict[tuple, Dict[Optional[str], List[BankStatementModel]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for row in rows:
            grouped[PaymentService._dedupe_key(row)][row.run_id].append(row)

        selected = []
        for runs in grouped.values():
            selected.extend(max(runs.values(), key=len))
        return sorted(selected, key=lambda row: row.id)

    def _proposals(
        self,
        session: Session,
        user_id: str,
        date_from: Optional[date],
        date_to: Optional[date],
    ) -> List[Dict[str, Any]]:
        """Match open purchase bills against bank debits not already linked."""
        bills = self._open_bills(session, user_id)
        paid_by_bill = self._paid_by_bill(session, user_id)
        bank_debits = self._user_bank_debits(session, user_id, date_from, date_to)

        linked_amount_by_row: Dict[int, float] = defaultdict(float)
        links = session.query(
            BillPaymentModel.bank_statement_id,
            BillPaymentModel.amount,
        ).filter(
            BillPaymentModel.user_id == user_id,
            BillPaymentModel.bank_statement_id.isnot(None),
        ).all()
        for row_id, amount in links:
            linked_amount_by_row[row_id] += float(amount)

        linked_amount_by_transaction: Dict[tuple, float] = defaultdict(float)
        if linked_amount_by_row:
            linked_rows = session.query(BankStatementModel).filter(
                BankStatementModel.id.in_(list(linked_amount_by_row))
            ).all()
            for row in linked_rows:
                linked_amount_by_transaction[self._dedupe_key(row)] += linked_amount_by_row[row.id]

        transactions = []
        for row in bank_debits:
            key = self._dedupe_key(row)
            linked = min(
                float(row.debit),
                linked_amount_by_transaction.get(key, 0.0),
            )
            linked_amount_by_transaction[key] = (
                linked_amount_by_transaction.get(key, 0.0) - linked
            )
            remaining = float(row.debit) - linked
            if remaining > _PAYMENT_TOLERANCE:
                transactions.append({
                    "id": row.id,
                    "date": row.date,
                    "amount": round(remaining, 2),
                    "narration": row.narration or "",
                })

        return suggest_payments(
            bills,
            transactions,
            already_paid=paid_by_bill,
            tolerance=_PAYMENT_TOLERANCE,
        )

    def suggest(
        self,
        user_id: str,
        date_from: Any = None,
        date_to: Any = None,
    ) -> Dict[str, Any]:
        """Suggest bill-to-bank links, optionally within a date range."""
        try:
            start = _to_date(date_from)
            end = _to_date(date_to)
        except (TypeError, ValueError):
            return _fail(
                "validation",
                "date_from and date_to must be ISO dates (YYYY-MM-DD).",
            )

        def _op(session: Session) -> Dict[str, Any]:
            proposals = self._proposals(session, user_id, start, end)
            return {
                "ok": True,
                "proposals": proposals,
                "counts": {
                    "high": sum(p["confidence"] == "high" for p in proposals),
                    "medium": sum(p["confidence"] == "medium" for p in proposals),
                },
            }

        return self.db_manager.run(_op)

    def confirm(
        self,
        user_id: str,
        links: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Validate and save user-confirmed bill payment links atomically.

        A link requires a positive amount, payment date, and purchase bill.
        Bank-row links are checked against the user's reconciliation data and
        cannot exceed either the debit amount or the bill's remaining balance.
        Existing bill/bank-row links are skipped idempotently.
        """
        if not isinstance(links, list) or not links:
            return _fail("validation", "links must be a non-empty list.")

        def _op(session: Session) -> Dict[str, Any]:
            errors: List[str] = []
            bills: Dict[str, BillModel] = {}
            clean_links: List[Dict[str, Any]] = []
            new_by_bill: Dict[str, float] = defaultdict(float)
            new_by_bank_row: Dict[int, float] = defaultdict(float)
            seen_pairs = set()

            for index, link in enumerate(links, 1):
                try:
                    amount = round(float(link.get("amount")), 2)
                except (TypeError, ValueError):
                    errors.append(f"link {index}: amount must be a number.")
                    continue

                paid_date = _parse_day(link.get("paid_date")) if link.get("paid_date") else None
                bill_id = link.get("bill_id")
                bank_row_id = link.get("bank_statement_id")

                if amount <= 0:
                    errors.append(f"link {index}: amount must be positive.")
                if paid_date is None:
                    errors.append(f"link {index}: paid_date is required.")
                if not bill_id:
                    errors.append(f"link {index}: bill_id is required.")
                    continue

                if bill_id not in bills:
                    bill = session.query(BillModel).filter(
                        BillModel.id == bill_id,
                        BillModel.user_id == user_id,
                        BillModel.direction == "input",
                    ).one_or_none()
                    if bill is None:
                        errors.append(f"link {index}: purchase bill not found.")
                        continue
                    bills[bill_id] = bill

                if bank_row_id is not None:
                    pair = (bill_id, bank_row_id)
                    if pair in seen_pairs:
                        errors.append(
                            f"link {index}: the same bill and bank row appear twice "
                            "in this request."
                        )
                        continue
                    seen_pairs.add(pair)

                    bank_row = session.query(BankStatementModel).join(
                        ReconciliationRunModel,
                        BankStatementModel.run_id == ReconciliationRunModel.id,
                    ).filter(
                        BankStatementModel.id == bank_row_id,
                        ReconciliationRunModel.user_id == user_id,
                    ).one_or_none()
                    if bank_row is None:
                        errors.append(f"link {index}: bank statement row not found.")
                        continue

                    existing_link = session.query(BillPaymentModel).filter(
                        BillPaymentModel.bill_id == bill_id,
                        BillPaymentModel.bank_statement_id == bank_row_id,
                    ).first()
                    if existing_link:
                        clean_links.append({
                            "bill_id": bill_id,
                            "amount": amount,
                            "paid_date": paid_date,
                            "row_id": bank_row_id,
                            "link": link,
                            "duplicate": True,
                        })
                        continue

                    already_on_row = sum(
                        float(payment.amount)
                        for payment in session.query(BillPaymentModel).filter(
                            BillPaymentModel.bank_statement_id == bank_row_id
                        ).all()
                    )
                    new_by_bank_row[bank_row_id] += amount
                    if already_on_row + new_by_bank_row[bank_row_id] > (
                        float(bank_row.debit) + _PAYMENT_TOLERANCE
                    ):
                        errors.append(
                            f"link {index}: more than the ₹{bank_row.debit:,.2f} debited "
                            "in that bank row."
                        )

                clean_links.append({
                    "bill_id": bill_id,
                    "amount": amount,
                    "paid_date": paid_date,
                    "row_id": bank_row_id,
                    "link": link,
                })
                new_by_bill[bill_id] += amount

            existing_by_bill = self._paid_by_bill(session, user_id)
            for bill_id, additional in new_by_bill.items():
                bill = bills.get(bill_id)
                if bill is None:
                    continue
                total = float((bill.raw_extracted_data or {}).get("grand_total") or 0)
                if total and existing_by_bill.get(bill_id, 0.0) + additional > (
                    total + _PAYMENT_TOLERANCE
                ):
                    number = (bill.raw_extracted_data or {}).get("invoice_number") or bill_id
                    errors.append(
                        f"bill {number}: payments would exceed the invoice total "
                        f"₹{total:,.2f}."
                    )

            if errors:
                return _fail("validation", *errors)

            created = []
            skipped = 0
            for item in clean_links:
                if item.get("duplicate"):
                    skipped += 1
                    continue

                link = item["link"]
                payment = BillPaymentModel(
                    user_id=user_id,
                    bill_id=item["bill_id"],
                    bank_statement_id=item["row_id"],
                    amount=item["amount"],
                    paid_date=item["paid_date"],
                    source="bank" if item["row_id"] is not None else "manual",
                    confidence=link.get("confidence"),
                    narration=(link.get("narration") or "")[:512] or None,
                    note=(link.get("note") or "")[:255] or None,
                )
                session.add(payment)
                session.flush()
                created.append(self._payment_dict(payment))

            return {
                "ok": True,
                "created": created,
                "skipped_existing": skipped,
            }

        return self.db_manager.run(_op)

    def record_manual(
        self,
        user_id: str,
        bill_id: str,
        amount: float,
        paid_date: str,
        note: str = "",
    ) -> Dict[str, Any]:
        """Record a payment without linking it to a bank statement row."""
        return self.confirm(
            user_id=user_id,
            links=[{
                "bill_id": bill_id,
                "amount": amount,
                "paid_date": paid_date,
                "note": note,
            }],
        )

    def auto_link(
        self,
        user_id: str,
        date_from: Any = None,
        date_to: Any = None,
    ) -> Dict[str, Any]:
        """Automatically save high-confidence suggestions and return medium ones for review."""
        suggestions = self.suggest(
            user_id=user_id,
            date_from=date_from,
            date_to=date_to,
        )
        if not suggestions.get("ok"):
            return suggestions

        links = []
        for proposal in suggestions["proposals"]:
            if proposal["confidence"] != "high":
                continue
            for bill in proposal["bills"]:
                links.append({
                    "bill_id": bill["bill_id"],
                    "amount": bill["amount"],
                    "paid_date": proposal["date"],
                    "bank_statement_id": proposal["txn_id"],
                    "confidence": "high",
                    "narration": proposal["narration"],
                })

        medium_count = suggestions["counts"]["medium"]
        if not links:
            return {
                "ok": True,
                "created": [],
                "skipped_existing": 0,
                "remaining_for_review": medium_count,
            }

        result = self.confirm(user_id=user_id, links=links)
        if result.get("ok"):
            result["remaining_for_review"] = medium_count
        return result

    def list_payments(
        self,
        user_id: str,
        bill_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List the user's recorded payments, optionally for one bill."""
        def _op(session: Session) -> Dict[str, Any]:
            query = session.query(BillPaymentModel).filter(
                BillPaymentModel.user_id == user_id
            )
            if bill_id:
                query = query.filter(BillPaymentModel.bill_id == bill_id)
            payments = query.order_by(BillPaymentModel.paid_date).all()
            return {
                "ok": True,
                "payments": [self._payment_dict(payment) for payment in payments],
            }

        return self.db_manager.run(_op)

    def delete_payment(
        self,
        user_id: str,
        payment_id: str,
    ) -> Dict[str, Any]:
        """Delete one payment record owned by the user."""
        def _op(session: Session) -> Dict[str, Any]:
            removed = session.query(BillPaymentModel).filter(
                BillPaymentModel.id == payment_id,
                BillPaymentModel.user_id == user_id,
            ).delete(synchronize_session=False)
            if not removed:
                return _fail("not_found", "Payment not found.")
            return {"ok": True}

        return self.db_manager.run(_op)
