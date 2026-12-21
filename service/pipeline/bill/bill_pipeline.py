from __future__ import annotations

from typing import Optional, Any, Dict

from sqlalchemy.orm import Session

from ledger import (
    TDSEngine, 
    JournalBuilder,
    _parse_day,
)
from database import (
    BillModel,
    BusinessProfileModel,
    User,
    UserType,
)

from entry_point import (
    parse_amount,
    get_direction,
    run_bill_extractor,
)

from ...ledger_service.store_ledger_data import PushLedgerData

from ...utils.helper import _safe_float, fy_label_for_date, _log_call
from ..._base import Base


class RunBill:
    def __init__(self) -> None:
        base = Base()
        self.db_manager = base.get_manager
        self.config = base.config
        self.ledger_service = PushLedgerData(db_manager=self.db_manager)
        
    
    @staticmethod
    def _default_profile(
        session: Session,
        user_id: str
    ) -> Optional[BusinessProfileModel]:
        return (
            session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id,
                BusinessProfileModel.is_default.is_(True)
            ).order_by(BusinessProfileModel.created_at).first()
        )

    @staticmethod
    def _normalized_gstin(gstin: Optional[str]) -> Optional[str]:
        value = "".join((gstin or "").split()).upper()
        return value or None

    @staticmethod
    def _resolve_bill_business(
        session: Session,
        user_id: str,
        gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        user = session.get(User, user_id)
        if user is None:
            return {"ok": False, "error": "User not found."}

        requested_gstin = RunBill._normalized_gstin(gstin)
        user_gstin = RunBill._normalized_gstin(user.gstin)

        if business_profile_id:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.id == business_profile_id,
                BusinessProfileModel.user_id == user_id,
            ).one_or_none()
            if profile is None:
                return {
                    "ok": False,
                    "error": "Business profile not found."
                }
            profile_gstin = RunBill._normalized_gstin(profile.gstin)
            if requested_gstin and requested_gstin != profile_gstin:
                return {
                    "ok": False,
                    "error": "GSTIN does not match the selected business profile.",
                }
            return {
                "ok": True,
                "gstin": profile_gstin,
                "business_profile_id": profile.id,
            }

        if requested_gstin:
            if requested_gstin == user_gstin:
                return {
                    "ok": True,
                    "gstin": user_gstin,
                    "business_profile_id": None,
                }

            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id,
                BusinessProfileModel.gstin == requested_gstin,
            ).one_or_none()
            if profile is None:
                return {
                    "ok": False,
                    "error": "GSTIN is not associated with this user.",
                }
            return {
                "ok": True,
                "gstin": requested_gstin,
                "business_profile_id": profile.id,
            }

        if user.user_type == UserType.INDIVIDUAL and user_gstin:
            return {
                "ok": True,
                "gstin": user_gstin,
                "business_profile_id": None,
            }

        profile = RunBill._default_profile(session, user_id)
        if profile is None:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id
            ).order_by(BusinessProfileModel.created_at).first()
        if profile is not None:
            return {
                "ok": True,
                "gstin": RunBill._normalized_gstin(profile.gstin),
                "business_profile_id": profile.id,
            }

        return {
            "ok": True,
            "gstin": user_gstin,
            "business_profile_id": None,
        }

    @_log_call
    def resolve_bill_business(
        self,
        user_id: str,
        gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.db_manager.run(
            lambda session: self._resolve_bill_business(
                session,
                user_id,
                gstin=gstin,
                business_profile_id=business_profile_id,
            )
        )

    @staticmethod
    def _profile_for_bill(
        session: Session,
        bill: BillModel,
    ) -> Optional[BusinessProfileModel]:
        if bill.business_profile_id:
            return session.query(BusinessProfileModel).filter(
                BusinessProfileModel.id == bill.business_profile_id,
                BusinessProfileModel.user_id == bill.user_id,
            ).one_or_none()
        if bill.business_gstin:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == bill.user_id,
                BusinessProfileModel.gstin == bill.business_gstin,
            ).one_or_none()
            if profile is not None:
                return profile
        return RunBill._default_profile(session, bill.user_id)
    
    @staticmethod
    def _normalize_bill_dict(
        bill_dict: dict,
        fallback_direction: str,
        source_file: Optional[str] = None,
        business_gstin: Optional[str] = None,
    ) -> dict:
        normalized = dict(bill_dict)
        document = bill_dict.get("document")
        document = document if isinstance(document, dict) else {}
        seller = next(
            (
                party for party in (
                    bill_dict.get("seller"),
                    bill_dict.get("supplier"),
                    bill_dict.get("vendor"),
                )
                if isinstance(party, dict) and party
            ),
            {},
        )
        buyer = bill_dict.get("buyer")
        buyer = buyer if isinstance(buyer, dict) else {}
        totals = bill_dict.get("totals")
        totals = totals if isinstance(totals, dict) else {}
        tax_rates = bill_dict.get("tax_rates")
        tax_rates = tax_rates if isinstance(tax_rates, dict) else {}

        parser_warnings = bill_dict.get("parser_warnings")
        if parser_warnings is None:
            parser_warnings = bill_dict.get("warnings") or []
        if isinstance(parser_warnings, str):
            parser_warnings = [parser_warnings]
        elif not isinstance(parser_warnings, (list, tuple)):
            parser_warnings = [parser_warnings]
        parser_warnings = [str(warning) for warning in parser_warnings]
        normalization_warnings = bill_dict.get("normalization_warnings") or []
        if isinstance(normalization_warnings, str):
            normalization_warnings = [normalization_warnings]
        else:
            normalization_warnings = list(normalization_warnings)

        def _warn(message: str) -> None:
            if message not in normalization_warnings:
                normalization_warnings.append(message)

        def _first(*values):
            return next((value for value in values if value not in (None, "")), None)

        def _text(value, *, uppercase: bool = False, compact: bool = False):
            if value is None:
                return None
            result = str(value).strip()
            if not result:
                return None
            if compact:
                result = "".join(result.split())
            if uppercase:
                result = result.upper()
            return result


        def _amount(key: str, *values):
            value = _first(*values)
            if value is None:
                return None
            parsed = parse_amount(value)
            if parsed is None:
                _warn(f"Could not normalize {key}: {value!r} is not a valid amount.")
                return None
            return round(float(parsed), 2)

        raw_date = _first(
            bill_dict.get("invoice_date"),
            document.get("invoice_date"),
        )
        parsed_date = _parse_day(raw_date)
        if raw_date is not None and parsed_date is None:
            _warn(f"Could not normalize invoice date {raw_date!r}.")

        raw_document_type = _text(
            _first(bill_dict.get("document_type"), document.get("document_type"))
        )
        document_type_key = (raw_document_type or "").lower().replace("_", " ")
        document_types = {
            "credit note": "Credit Note",
            "debit note": "Debit Note",
            "tax invoice": "Tax Invoice",
            "invoice": "Invoice",
            "bill of supply": "Bill of Supply",
            "purchase order": "Purchase Order",
        }
        document_type = document_types.get(document_type_key, raw_document_type)

        raw_return_type = _text(
            _first(bill_dict.get("return_type"), document.get("return_type"))
        )
        return_type_key = (raw_return_type or "").lower().replace(" ", "_")
        return_context = _text(
            _first(bill_dict.get("return_context"), document.get("return_context"))
        )
        return_context = (return_context or "").lower().replace(" ", "_") or None
        if return_context not in {"sales_return", "purchase_return"}:
            return_context = None
        if (
            return_context is None
            and document_type not in {"Credit Note", "Debit Note"}
            and return_type_key in {
            "sales_return", "purchase_return",
            }
        ):
            return_context = return_type_key

        if document_type == "Credit Note":
            return_type = "credit_note"
        elif document_type == "Debit Note":
            return_type = "debit_note"
        else:
            return_type = {
                "credit_note": "credit_note",
                "sales_return": "credit_note",
                "debit_note": "debit_note",
                "purchase_return": "debit_note",
            }.get(return_type_key)

        invoice_type = _text(
            _first(bill_dict.get("invoice_type"), document.get("invoice_type"))
        )
        if invoice_type:
            invoice_type = (
                invoice_type.upper()
                if invoice_type.strip().upper() in {"B2B", "B2C"}
                else invoice_type.strip().title()
            )

        fields = {
            "invoice_number": _text(_first(
                bill_dict.get("invoice_number"), document.get("invoice_number")
            )),
            "invoice_date": parsed_date.isoformat() if parsed_date else None,
            "original_invoice_number": _text(_first(
                bill_dict.get("original_invoice_number"),
                document.get("original_invoice_number"),
            )),
            "document_type": document_type,
            "invoice_type": invoice_type,
            "return_type": return_type,
            "return_context": return_context,
            "place_of_supply": _text(_first(
                bill_dict.get("place_of_supply"), document.get("place_of_supply")
            )),
            "payment_mode": _text(_first(
                bill_dict.get("payment_mode"), document.get("payment_mode")
            )),
            "amount_in_words": _text(_first(
                bill_dict.get("amount_in_words"), document.get("amount_in_words")
            )),
            "notes": _text(_first(bill_dict.get("notes"), document.get("notes"))),
            "currency": _text(_first(
                bill_dict.get("currency"), document.get("currency")
            )),
            "vendor_name": _text(_first(
                bill_dict.get("vendor_name"), seller.get("name")
            )),
            "vendor_gstin": _text(
                _first(bill_dict.get("vendor_gstin"), seller.get("gstin")),
                uppercase=True,
                compact=True,
            ),
            "vendor_pan": _text(
                _first(bill_dict.get("vendor_pan"), seller.get("pan")),
                uppercase=True,
                compact=True,
            ),
            "vendor_address": _text(_first(
                bill_dict.get("vendor_address"), seller.get("address")
            )),
            "buyer_name": _text(_first(
                bill_dict.get("buyer_name"), buyer.get("name")
            )),
            "buyer_gstin": _text(
                _first(bill_dict.get("buyer_gstin"), buyer.get("gstin")),
                uppercase=True,
                compact=True,
            ),
            "buyer_pan": _text(
                _first(bill_dict.get("buyer_pan"), buyer.get("pan")),
                uppercase=True,
                compact=True,
            ),
            "buyer_address": _text(_first(
                bill_dict.get("buyer_address"), buyer.get("address")
            )),
        }
        for key in ("subtotal", "taxable_amount", "discount", "cgst_amount",
                    "sgst_amount", "igst_amount", "cess_amount", "total_tax",
                    "other_charges", "round_off", "grand_total"):
            fields[key] = _amount(key, bill_dict.get(key), totals.get(key))

        normalized.update(fields)
        normalized["seller"] = seller if seller else bill_dict.get("seller")
        normalized["buyer"] = buyer if buyer else bill_dict.get("buyer")
        normalized["supplier"] = bill_dict.get("supplier", seller or None)
        normalized["vendor"] = bill_dict.get("vendor", seller or None)

        component_taxes = [
            normalized.get("cgst_amount"),
            normalized.get("sgst_amount"),
            normalized.get("igst_amount"),
            normalized.get("cess_amount"),
        ]
        if any(amount is not None for amount in component_taxes):
            computed_tax = round(sum(amount or 0.0 for amount in component_taxes), 2)
            stated_tax = normalized.get("total_tax")
            if stated_tax is not None and abs(stated_tax - computed_tax) > 0.01:
                _warn("total_tax differs from the sum of the GST component amounts.")
            normalized["total_tax"] = computed_tax

        if normalized.get("taxable_amount") is None and normalized.get("subtotal") is not None:
            normalized["taxable_amount"] = round(
                normalized["subtotal"] - (normalized.get("discount") or 0.0), 2
            )
        if normalized.get("taxable_amount") is not None and normalized["taxable_amount"] < 0:
            _warn("Discount exceeds subtotal; verify the bill totals.")

        for key in ("cgst", "sgst", "igst", "cess"):
            rate = _amount(
                f"{key}_rate",
                bill_dict.get(f"{key}_rate"),
                tax_rates.get(key),
            )
            component_amount = normalized.get(f"{key}_amount")
            taxable_amount = normalized.get("taxable_amount")
            if rate is None and component_amount is not None and taxable_amount:
                rate = round(component_amount / taxable_amount * 100, 4)
            normalized[f"{key}_rate"] = rate

        if normalized.get("grand_total") is None:
            taxable_amount = normalized.get("taxable_amount")
            total_tax = normalized.get("total_tax") or 0.0
            other_charges = normalized.get("other_charges") or 0.0
            round_off = normalized.get("round_off") or 0.0
            if taxable_amount is not None:
                normalized["grand_total"] = round(
                    taxable_amount + total_tax + other_charges + round_off, 2
                )
        elif normalized.get("taxable_amount") is not None:
            expected_total = round(
                normalized["taxable_amount"]
                + (normalized.get("total_tax") or 0.0)
                + (normalized.get("other_charges") or 0.0)
                + (normalized.get("round_off") or 0.0),
                2,
            )
            if abs(normalized["grand_total"] - expected_total) > 1.0:
                _warn(
                    "grand_total does not equal taxable amount + tax + other charges + round-off."
                )

        raw_items = bill_dict.get("items") or []
        if not isinstance(raw_items, list):
            _warn("Line items are not a list and could not be normalized.")
            raw_items = []
        normalized_items = []
        for index, item in enumerate(raw_items, 1):
            if not isinstance(item, dict):
                _warn(f"Line item {index} is not an object and was skipped.")
                continue
            normalized_item = dict(item)
            for key in (
                "quantity", "rate", "discount", "taxable_amount", "cgst_rate",
                "cgst_amount", "sgst_rate", "sgst_amount", "igst_rate",
                "igst_amount", "cess_rate", "cess_amount", "tax_rate",
                "gst_rate", "total",
            ):
                normalized_item[key] = _amount(
                    f"items[{index - 1}].{key}", item.get(key)
                )
            normalized_item["hsn_sac"] = _text(_first(
                item.get("hsn_sac"), item.get("hsn_code"), item.get("sac_code")
            ))
            normalized_item["amount"] = _amount(
                f"items[{index - 1}].amount",
                item.get("taxable_amount"),
                item.get("amount"),
                item.get("total"),
            )
            normalized_item["description"] = _text(item.get("description"))
            normalized_item["unit"] = _text(
                _first(item.get("unit"), item.get("uom"))
            )
            normalized_items.append(normalized_item)
        normalized["items"] = normalized_items

        normalized["parser_warnings"] = parser_warnings
        normalized["normalization_warnings"] = normalization_warnings
        normalized["warnings"] = list(dict.fromkeys(
            [*parser_warnings, *normalization_warnings]
        ))

        fallback = fallback_direction.strip().lower()
        if fallback not in {"input", "output"}:
            raise ValueError("fallback_direction must be 'input' or 'output'.")
        gstin_direction = (
            get_direction(bill_dict, provided_gstin=business_gstin)
            if business_gstin
            else None
        )
        parser_direction = str(
            gstin_direction or normalized.get("direction") or ""
        ).strip().lower()
        direction = {
            "sale": "output",
            "output": "output",
            "purchase": "input",
            "input": "input",
        }.get(parser_direction, fallback)

        normalized["direction"] = direction
        normalized["_direction"] = direction

        is_return = (
            normalized.get("return_type") == "credit_note"
            or normalized.get("return_context") in {
                "sales_return", "purchase_return"
            }
        )
        normalized["_accounting_return_type"] = (
            "sales_return" if direction == "output" else "purchase_return"
        ) if is_return else None
        
        if "_status" not in normalized:
            normalized["_status"] = (
                "ok" if _safe_float(normalized.get("grand_total")) > 0 else "failed"
            )
        
        if source_file and "_source_file" not in normalized:
            normalized["_source_file"] = source_file
        
        return normalized
    
    
    @staticmethod
    def _run_ocr_and_extract(
        image_path: str,
        direction: str,
        gstin: Optional[str] = None
    ) -> dict:
        bill_dict = run_bill_extractor(
            file_path=image_path, 
            provided_gstin=gstin
        )
        return RunBill._normalize_bill_dict(
            bill_dict=bill_dict,
            source_file=image_path,
            fallback_direction=direction,
            business_gstin=gstin,
        )


    @_log_call
    def create_bill(
        self,
        user_id: str,
        direction: str,
        source_file: Optional[str] = None,
        raw_extracted_data: Optional[dict] = None,
        business_gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> str:
        def _op(session: Session) -> str:
            bill = BillModel(
                user_id=user_id,
                direction=direction,
                business_gstin=business_gstin,
                business_profile_id=business_profile_id,
                source_file=source_file,
                raw_extracted_data=raw_extracted_data,
                status="pending",
            )
            session.add(bill)
            session.flush()
            return bill.id

        return self.db_manager.run(_op)


    @_log_call
    def list_bills(
        self,
        user_id: str,
        status: Optional[str] = None,
        direction: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List a user's bills, optionally filtered by processing status or direction."""
        def _op(session: Session) -> Dict[str, Any]:
            query = session.query(BillModel).filter(BillModel.user_id == user_id)
            if status:
                query = query.filter(BillModel.status == status)
            if direction:
                query = query.filter(BillModel.direction == direction)

            bills = query.order_by(BillModel.created_at.desc()).limit(200).all()
            bill_rows = []
            for bill in bills:
                raw = (
                    bill.raw_extracted_data
                    if isinstance(bill.raw_extracted_data, dict)
                    else {}
                )
                document = raw.get("document")
                document = document if isinstance(document, dict) else {}
                warnings = raw.get("warnings") or []
                if isinstance(warnings, str):
                    warnings = [warnings]
                bill_rows.append({
                    "id": bill.id,
                    "vendor_name": bill.vendor_name,
                    "invoice_number": bill.invoice_number,
                    "original_invoice_number": (
                        raw.get("original_invoice_number")
                        or document.get("original_invoice_number")
                    ),
                    "direction": bill.direction,
                    "business_gstin": bill.business_gstin,
                    "business_profile_id": bill.business_profile_id,
                    "invoice_date": bill.bill_date.isoformat() if bill.bill_date else None,
                    "bill_date": bill.bill_date.isoformat() if bill.bill_date else None,
                    "warnings": warnings,
                    "status": bill.status,
                    "error_message": bill.error_message,
                    "created_at": bill.created_at.isoformat() if bill.created_at else None,
                })
            return {
                "count": len(bills),
                "bills": bill_rows,
            }

        return self.db_manager.run(_op)
    
    
    @_log_call
    def process_bill(
        self,
        bill_id: str,
        gstin: Optional[str] = None,
    ) -> Dict[str, Any]:

        def _op(session: Session) -> Dict[str, Any]:
            bill = session.query(BillModel).filter(
                BillModel.id == bill_id
            ).first()
            if bill is None:
                return {
                    "status": "error",
                    "message": f"Bill {bill_id} not found"
                }

            try:
                if bill.business_gstin is None and bill.business_profile_id is None:
                    business = self._resolve_bill_business(
                        session,
                        bill.user_id,
                        gstin=gstin,
                    )
                    if not business["ok"]:
                        raise ValueError(business["error"])
                    bill.business_gstin = business["gstin"]
                    bill.business_profile_id = business["business_profile_id"]

                bill_dict = bill.raw_extracted_data
                if not bill_dict:
                    if not bill.source_file:
                        raise ValueError("Bill has neither raw_extracted_data nor source_file")

                    bill_dict = self._run_ocr_and_extract(
                        bill.source_file,
                        direction=bill.direction,
                        gstin=bill.business_gstin,
                    )
                    bill.raw_extracted_data = bill_dict
                    session.commit()
                
                else:
                    bill_dict = self._normalize_bill_dict(
                        bill_dict=bill_dict,
                        source_file=bill.source_file,
                        fallback_direction=bill.direction,
                        business_gstin=bill.business_gstin,
                    )
                    bill.raw_extracted_data = bill_dict

                invoice_date = _parse_day(bill_dict.get("invoice_date"))
                if invoice_date is not None:
                    bill.bill_date = invoice_date

                bill.invoice_number = bill.invoice_number or bill_dict.get("invoice_number")
                bill.vendor_name = bill.vendor_name or bill_dict.get("vendor_name")
                bill.direction = bill_dict.get("_direction", bill.direction or "input")

                journal_entry = JournalBuilder(bill=bill_dict).to_journal_entry()
                if journal_entry is None:
                    bill.status = "failed"
                    bill.error_message = "Could not build a journal entry from this bill (bad/incomplete extraction)."
                    session.commit()
                    return {
                        "status": "failed",
                        "bill_id": bill_id,
                        "direction": bill.direction,
                        "business_gstin": bill.business_gstin,
                        "reason": bill.error_message
                    }

                profile = self._profile_for_bill(session, bill)
                tds_engine = TDSEngine(
                    financial_year=fy_label_for_date(journal_entry.date),
                    deductor_tan=profile.tan if profile else None,
                    deductor_name=profile.legal_name if profile else None
                )

                identity = tds_engine.resolve_identity(bill=bill_dict)
                self.ledger_service.prime_tds_engine_aggregates(
                    user_id=bill.user_id,
                    deductee_name=bill_dict.get("vendor_name") or bill_dict.get("buyer_name") or "Unknown Vendor",
                    financial_year=tds_engine.financial_year,
                    tds_engine=tds_engine,
                    deductee_key=identity.key,
                    session=session,
                )

                tds_result = tds_engine.process_bill(
                    bill=bill_dict,
                    journal_entry=journal_entry
                )
                
                self.ledger_service.persist_tds_engine_aggregates(
                    user_id=bill.user_id,
                    financial_year=tds_engine.financial_year,
                    tds_engine=tds_engine,
                    session=session,
                )

                journal_model = self.ledger_service.push_journal_entry(
                    user_id=bill.user_id,
                    journal_entry=tds_result.journal_entry,
                    bill=bill,
                    session=session,
                )
                if journal_model is None:
                    raise RuntimeError("Failed to persist journal entry")

                tds_model = None
                if tds_result.tds_applied and tds_result.tds_entry is not None:
                    tds_model = self.ledger_service.push_tds_entry(
                        user_id=bill.user_id,
                        tds_entry=tds_result.tds_entry,
                        journal_entry_model=journal_model,
                        session=session,
                    )

                bill.status = "processed"
                bill.error_message = None
                session.commit()

                return {
                    "status": "success",
                    "bill_id": bill_id,
                    "journal_entry_id": journal_model.entry_id,
                    "direction": bill.direction,
                    "business_gstin": bill.business_gstin,
                    "business_profile_id": bill.business_profile_id,
                    "tds_applied": bool(tds_model),
                    "tds_entry_id": tds_model.entry_id if tds_model else None,
                    "warnings": list(dict.fromkeys([
                        *bill_dict.get("warnings", []),
                        *tds_result.warnings,
                    ])),
                }

            except Exception as e:
                bill.status = "failed"
                bill.error_message = str(e)
                session.commit()
                raise
            
        return self.db_manager.run(_op)
