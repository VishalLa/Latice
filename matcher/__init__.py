from typing import Any, List, Optional

from .fuzzy_matcher import run_fuzzy_matcher, FuzzyMatcher
from .base import Matcher
from .exact_match import match as exact_matcher
from .ai_matcher import AIMatcher
from .utils.confidence import annotate_match_confidence
from .same_side_detect import detect_same_side
from .memory_matcher.memory_matcher import MatchMemory, MemoryMatcher
from .memory_matcher.journal_account_memory import JournalAccountMemory
from .memory_matcher.memory_backend import SQLAlchemyBackend
from .residual_reconciler import ResidualReconciler

from app.shared.settings import Settings

from langchain_ollama import ChatOllama

__all__ = [
    "Matcher",
    "FuzzyMatcher",
    "AIMatcher",
    "MemoryMatcher",
    "ResidualReconciler",
    "MatchMemory",
    "JournalAccountMemory",
    "SQLAlchemyBackend",
    "reconcile",
]

TOLERANCES = {
    "EXACT":              0.0,
    "ROUNDING_DIFFERENCE": 2.0,
    "TIMING_DIFFERENCE":   2.0,   
    "AI_MATCHER":          5.0,
    "TRANSPOSITION":       0.0,   
    "DEFAULT":             1.0,
}
LOW_QUALITY_CONFIDENCE_BAR: float = 0.5

def _quality_summary(all_matches: list) -> dict:
    if not all_matches:
        return {
            "average_confidence":           None,
            "low_confidence_match_count":    0,
            "low_confidence_match_pct":      0.0,
            "by_adjustment_type":            {},
        }

    confidences = [m.get("confidence_numeric", 0.0) for m in all_matches]
    avg = sum(confidences) / len(confidences)

    low_count = sum(1 for c in confidences if c < LOW_QUALITY_CONFIDENCE_BAR)
    low_pct   = round(100.0 * low_count / len(all_matches), 1)

    by_type: dict = {}
    for m in all_matches:
        label = m.get("adjustment_type") or m.get("match_phase") or "Unlabeled"
        bucket = by_type.setdefault(label, {"count": 0, "confidence_sum": 0.0})
        bucket["count"] += 1
        bucket["confidence_sum"] += m.get("confidence_numeric", 0.0)

    by_adjustment_type = {
        label: {
            "count":              v["count"],
            "average_confidence": round(v["confidence_sum"] / v["count"], 3),
        }
        for label, v in by_type.items()
    }

    return {
        "average_confidence":         round(avg, 3),
        "low_confidence_match_count": low_count,
        "low_confidence_match_pct":   low_pct,
        "by_adjustment_type":         by_adjustment_type,
    }


def reconcile(
    config: Settings,
    ledger_result: dict,
    bank_result: dict,
    all_warnings: list,
    same_side: bool = True,
    auto_detect_same_side: bool = True,
    memory:  Optional["MatchMemory"] = None,
    journal_account_memory: Optional[Any] = None,
    llm: Optional[ChatOllama] = None,
    enable_ai_matching: bool = True,
    enable_residual_reconciliation: bool = True
) -> dict:
    gl_records   = ledger_result["records"]
    bank_records = bank_result["records"]

    print("[reconcile] Phase 0: same-side detection starting")
    if auto_detect_same_side:
        detection = detect_same_side(gl_records, bank_records)
        if detection.confident:
            if detection.same_side != same_side:
                all_warnings.append(
                    f"Detected ledger/bank orientation same_side="
                    f"{detection.same_side}, which differs from the configured "
                    f"same_side={same_side}; continuing with the configured "
                    f"value. Detection reason: {detection.reason}."
                )
    else:
        print("[reconcile] Phase 0: same-side detection skipped")

    print(f"[reconcile] Phase 1: exact matching starting ({len(gl_records)} ledger, {len(bank_records)} bank)")
    exact_match_result = exact_matcher(
        gl_records=gl_records,
        bank_records=bank_records,
        same_side=same_side,
        amount_tol=TOLERANCES.get("EXACT", 0.0)
    )
    print(f"[reconcile] Phase 1: exact matching complete ({len(exact_match_result.get('EXACT_MATCHES', []))} matches)")

    print("[reconcile] Phase 2: fuzzy matching starting")
    fuzzy_match_result = run_fuzzy_matcher(
        pending_ledger=exact_match_result.get("PENDING_FUZZY_LEDGER", []),
        pending_bank=exact_match_result.get("PENDING_FUZZY_BANK", []),
        tolerances=TOLERANCES,
        same_side=same_side,
    )
    print(f"[reconcile] Phase 2: fuzzy matching complete ({len(fuzzy_match_result.get('FUZZY_MATCHES', []))} matches)")

    residual_ledger = fuzzy_match_result["UNRECONCILED_ITEMS"]["ledger"]
    residual_bank   = fuzzy_match_result["UNRECONCILED_ITEMS"]["bank"]

    memory_matches: List[dict] = []
    memory_review_queue: List[dict] = []

    print("[reconcile] Phase 3: memory matching starting")
    if memory is not None and residual_ledger and residual_bank:
        memory_engine = MemoryMatcher(
            pending_ledger=residual_ledger,
            pending_bank=residual_bank,
            memory=memory,
            same_side=same_side,
            amount_tol=TOLERANCES.get("TIMING_DIFFERENCE", 2.0),
        )
        memory_matches, residual_ledger, residual_bank = memory_engine.match(
            review_queue=memory_review_queue
        )
        print(f"[reconcile] Phase 3: memory matching complete ({len(memory_matches)} matches)")
    elif memory is None:
        print("[reconcile] Phase 3: memory matching skipped (no memory store)")
    else:
        print("[reconcile] Phase 3: memory matching skipped (one or both residual pools are empty)")

    ai_input_payload = {
        "UNRECONCILED_LEDGER": residual_ledger,
        "UNRECONCILED_BANK":   residual_bank,
        "MATCHED":             [],
    }

    if enable_ai_matching:
        print(f"[reconcile] Phase 4: AI matching starting ({len(residual_ledger)} ledger, {len(residual_bank)} bank)")
        ai_engine = AIMatcher(
            config=config,
            pending_ledger=residual_ledger,
            pending_bank=residual_bank,
            tol=TOLERANCES.get("AI_MATCHER", 5.0),
            same_side=same_side,
            llm=llm,
        )
        ai_pipeline_output = ai_engine.match(ai_input_payload)
        ai_matcher_result = ai_pipeline_output["FINAL_RESULT"]
        print("[reconcile] Phase 4: AI matching complete")
    else:
        print("[reconcile] Phase 4: AI matching skipped (disabled)")
        ai_matcher_result = {
            "AI_MATCHES": [],
            "AI_MANY_MATCHES": [],
            "AUDIT_QUEUE": [],
            "FINAL_RESIDUALS_LEDGER": residual_ledger,
            "FINAL_RESIDUALS_BANK": residual_bank,
            "ai_skipped": True,
            "ai_skip_reason": "AI matching disabled by caller",
        }

    combined_ai_matches = (
        ai_matcher_result.get("AI_MATCHES",      []) +
        ai_matcher_result.get("AI_MANY_MATCHES", [])
    )

    ai_audit_queue = ai_matcher_result.get("AUDIT_QUEUE", [])

    final_unreconciled = {
        "ledger": ai_matcher_result.get("FINAL_RESIDUALS_LEDGER", []),
        "bank":   ai_matcher_result.get("FINAL_RESIDUALS_BANK",   []),
    }

    ai_skipped = ai_matcher_result.get("ai_skipped", False)
    if ai_skipped:
        reason = ai_matcher_result.get("ai_skip_reason", "unknown error")
        if reason == "AI matching disabled by caller":
            all_warnings.append(
                "AI matching was disabled by caller; deterministic residual "
                "reconciliation will continue."
            )
        else:
            all_warnings.append(
                f"AI matcher was unavailable and skipped: {reason}. "
                "Remaining records continue to residual reconciliation."
            )

    residual_result: Optional[dict] = None
    if not enable_residual_reconciliation:
        print("[reconcile] Phase 5: residual reconciliation skipped (disabled)")
    elif final_unreconciled["ledger"] or final_unreconciled["bank"]:
        print(f"[reconcile] Phase 5: residual reconciliation starting ({len(final_unreconciled['ledger'])} ledger, {len(final_unreconciled['bank'])} bank)")
        residual_engine = ResidualReconciler(
            pending_ledger=final_unreconciled["ledger"],
            pending_bank=final_unreconciled["bank"],
            config=config,
            same_side=same_side,
            llm=llm,
            enable_llm=enable_ai_matching,
            journal_account_memory=journal_account_memory,
        )
        residual_result = residual_engine.match()
        print("[reconcile] Phase 5: residual reconciliation complete")
        if residual_result["stats"].get("ai_skipped"):
            all_warnings.append(
                f"Residual journal-entry drafting fell back to heuristic rules: "
                f"{residual_result['stats'].get('ai_skip_reason', 'AI layer unavailable')}."
            )
        # Shrink the final unreconciled pool to whatever steps 2-5 didn't resolve.
        final_unreconciled = {
            "ledger": residual_result["still_unreconciled_ledger"],
            "bank":   residual_result["still_unreconciled_bank"],
        }
    else:
        print("[reconcile] Phase 5: residual reconciliation skipped (no residual records)")

    exact_matches_annotated = [
        annotate_match_confidence({**m, "match_phase": "exact"})
        for m in exact_match_result.get("EXACT_MATCHES", [])
    ]
    fuzzy_matches_annotated = [
        annotate_match_confidence({**m, "match_phase": "fuzzy"})
        for m in fuzzy_match_result.get("FUZZY_MATCHES", [])
    ]
    ai_matches_annotated = [
        annotate_match_confidence({
            **m, "match_phase": "ai", "review_status": "unconfirmed"
        })
        for m in combined_ai_matches
    ]
    ai_audit_queue_annotated = [
        annotate_match_confidence({**m, "match_phase": "ai_audit_queue"})
        for m in ai_audit_queue
    ]

    memory_matches_annotated = [
        annotate_match_confidence(m) for m in memory_matches
    ]

    all_matches_for_quality = (
        exact_matches_annotated + fuzzy_matches_annotated +
        ai_matches_annotated + memory_matches_annotated
    )
    quality = _quality_summary(all_matches_for_quality)

    memory_stats: Optional[dict] = None
    if memory is not None:
        gl_by_id = {
            str(getattr(gl, "ledger_id", "")): getattr(gl, "account_name", "")
            for gl in gl_records
        }
        bank_by_id = {
            str(getattr(b, "row_index", "")): getattr(b, "narration", "")
            for b in bank_records
        }

        memory.record_matches_from_records(
            exact_match_result.get("EXACT_MATCHES", []), gl_by_id, bank_by_id, "exact"
        )
        memory.record_matches_from_records(
            fuzzy_match_result.get("FUZZY_MATCHES", []), gl_by_id, bank_by_id, "fuzzy"
        )
        memory.record_matches_from_records(
            memory_matches, gl_by_id, bank_by_id, "memory"
        )
        memory_stats = memory.stats()

    return {
        "bank_name":        bank_result.get("bank_name"),
        "template_version": bank_result.get("template_version"),
        "summary": {
            "ledger_records":      len(gl_records),
            "bank_records":        len(bank_records),
            "exact_matches":       len(exact_match_result.get("EXACT_MATCHES", [])),
            "fuzzy_matches":       len(fuzzy_match_result.get("FUZZY_MATCHES", [])),
            "proposed_many_to_many_matches": len(fuzzy_match_result.get("PROPOSED_MATCHES", [])),
            "many_to_many":        fuzzy_match_result.get("M2M_STATS", {}),
            "memory_matches":      len(memory_matches_annotated),
            "ai_calls_saved":      len(memory_matches_annotated),
            "ai_matches":          len(combined_ai_matches),
            "ai_audit_queue":      len(ai_audit_queue),
            "unreconciled_ledger": len(final_unreconciled["ledger"]),
            "unreconciled_bank":   len(final_unreconciled["bank"]),
            "ai_skipped":          ai_skipped,
            "match_quality":       quality,
            "memory":              memory_stats,
            "residual_reconciliation": (
                residual_result["stats"] if residual_result else None
            ),
        },
        "EXACT_MATCHES":      exact_matches_annotated,
        "FUZZY_MATCHES":      fuzzy_matches_annotated,
        "PROPOSED_MATCHES":   fuzzy_match_result.get("PROPOSED_MATCHES", []),
        "MEMORY_MATCHES":     memory_matches_annotated,
        "AI_MATCHES":         ai_matches_annotated,
        "AI_AGENT":           ai_matches_annotated,
        "AI_AUDIT_QUEUE":     ai_audit_queue_annotated,  # low-confidence → human review
        "RESIDUAL_TIMING_MATCHES":    (residual_result or {}).get("timing_matches", []),
        "RESIDUAL_SPLIT_MATCHES":     (residual_result or {}).get("split_matches", []),
        "SUGGESTED_JOURNAL_ENTRIES":  (residual_result or {}).get("suggested_journal_entries", []),
        "HUMAN_REVIEW_QUEUE":         memory_review_queue + (residual_result or {}).get("human_review_queue", []) + [
            {"candidate_id": item["candidate_id"], "reason": "many_to_many_candidate"}
            for item in fuzzy_match_result.get("PROPOSED_MATCHES", [])
        ],
        "UNRECONCILED_ITEMS": final_unreconciled,
        "IGNORED_METADATA":   fuzzy_match_result.get("IGNORED_METADATA",   []),
        "AUDIT_INVESTIGATION": fuzzy_match_result.get("AUDIT_INVESTIGATION", []),
        "warnings":           all_warnings,
    }
