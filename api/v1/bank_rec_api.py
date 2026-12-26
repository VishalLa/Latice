from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Optional, Tuple

from flask import Blueprint, jsonify, request
from werkzeug.utils import secure_filename

from service.client import ServiceClient, celery_app, enqueue_task

from app.shared.message import EntryProcessMsg, T_ENTRY_PROCESS
from app.shared.status import get_status, request_cancel, set_status
from app.shared.storage import resolve, run_ref, save_stream
from app.shared.utils import run_quota

from ..helper import api_decrator
from .._scope import scoped_user_id


app = Blueprint("bank_rec_api", __name__)

_result_service: Optional[ServiceClient] = None
_journal_posting: Optional[ServiceClient] = None


def _services() -> Tuple[None, ServiceClient, ServiceClient]:
    global _result_service, _journal_posting
    if _result_service is None:
        _result_service = ServiceClient("result")
        
    if _journal_posting is None:
        _journal_posting = ServiceClient("journal")
        
    return None, _result_service, _journal_posting


def _allowed(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in {"csv", "xlsx", "pdf"}


def _revoke_run_tasks(run_id: str) -> None:
    """Revoke queued and active Celery tasks whose arguments include this run."""
    inspector = celery_app.control.inspect(timeout=2)
    active = inspector.active() or {}
    reserved = inspector.reserved() or {}
    scheduled = inspector.scheduled() or {}

    def includes_run(value: Any) -> bool:
        if value == run_id:
            return True
        if isinstance(value, dict):
            return any(includes_run(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(includes_run(item) for item in value)
        if isinstance(value, str):
            return run_id in value
        return False

    active_ids = set()
    for worker_tasks in active.values():
        for task in worker_tasks:
            if includes_run(task.get("args")) or includes_run(task.get("kwargs")):
                active_ids.add(task.get("id"))

    task_ids = set(active_ids)
    for worker_tasks in (*reserved.values(), *scheduled.values()):
        for task in worker_tasks:
            request = task.get("request", task)
            if includes_run(request.get("args")) or includes_run(request.get("kwargs")):
                task_ids.add(request.get("id"))
                
    # The initial entry task is explicitly assigned the run id.
    task_ids.add(run_id)
    for task_id in task_ids - {None}:
        celery_app.control.revoke(
            task_id,
            terminate=task_id in active_ids,
            signal="SIGTERM",
        )


@app.route("/reconciliation/options", methods=["GET"])
@api_decrator("normal")
def reconciliation_options():
    """Advertise options supported through the microservice worker chain."""
    return jsonify({"enable_ai_matching": True}), 200


@app.route("/reconciliation", methods=["POST"])
@api_decrator("heavy")
def start_reconciliation():
    ledger_file = request.files.get("ledger_file")
    bank_file = request.files.get("bank_file")
    run_name = (request.form.get("run_name") or "").strip() or None
    bank_name = (request.form.get("bank_name") or "").strip() or None
    raw_enable_ai = (request.form.get("enable_ai_matching") or "true").strip().lower()
    if raw_enable_ai not in {"true", "false", "1", "0", "yes", "no"}:
        return jsonify({
            "ok": False,
            "error": "enable_ai_matching must be a boolean"
        }), 400

    enable_ai_matching = raw_enable_ai in {"true", "1", "yes"}
    print(f"[bank-rec-api] enable_ai_matching={enable_ai_matching}")
    
    if not ledger_file or not bank_file or not ledger_file.filename or not bank_file.filename:
        return jsonify({
            "ok": False,
            "error": "ledger_file and bank_file are required"
        }), 400
        
    if not _allowed(ledger_file.filename) or not _allowed(bank_file.filename):
        return jsonify({
            "ok": False,
            "error": "Ledger files must be CSV, XLSX, or PDF; bank statements must be CSV or XLSX"
        }), 400

    if bank_name and len(bank_name) > 128:
        return jsonify({
            "ok": False,
            "error": "bank_name must be 128 characters or fewer"
        }), 400

    run_id = uuid.uuid4().hex
    user_id = str(scoped_user_id()[0])
    role = str(scoped_user_id()[1])
    if role == "test":
        return jsonify({
            "ok": False,
            "message": "This account is only of test prupose you cannot run any pipeleine"
        }), 403
        
    if not run_quota.acquire(user_id, run_id):
        return jsonify({
            "ok": False,
            "error": "Too many active reconciliations. Wait for one to finish and try again.",
        }), 429
        
    ledger_extension = Path(secure_filename(ledger_file.filename)).suffix.lower()
    bank_extension = Path(secure_filename(bank_file.filename)).suffix.lower()
    
    ledger_ref = run_ref(run_id, "raw", f"ledger{ledger_extension}")
    bank_ref = run_ref(run_id, "raw", f"bank{bank_extension}")
    
    message = EntryProcessMsg(
        run_id=run_id,
        user_id=user_id,
        ledger_ref=ledger_ref,
        bank_ref=bank_ref,
        options={
            "run_name": run_name,
            "bank_name": bank_name,
            "enable_ai_matching": enable_ai_matching,
        },
    )
    
    try:
        save_stream(
            ref=ledger_ref, 
            fileobj=ledger_file.stream
        )
        save_stream(
            ref=bank_ref, 
            fileobj=bank_file.stream
        )
        set_status(
            run_id=run_id, 
            stage="entry", 
            state="queued", 
            user_id=user_id
        )
        enqueue_task(
            T_ENTRY_PROCESS,
            args=[message.to_dict()],
            task_id=run_id,
        )
    except Exception:
        run_quota.release(user_id, run_id)
        resolve(ledger_ref).unlink(missing_ok=True)
        resolve(bank_ref).unlink(missing_ok=True)
        set_status(
            run_id=run_id,
            stage="entry",
            state="failed",
            error="Could not submit reconciliation to the worker queue",
            user_id=user_id,
        )
        raise

    return jsonify({
        "ok": True,
        "run_id": run_id,
        "task_id": run_id,
        "run_name": run_name,
        "bank_name": bank_name,
        "enable_ai_matching": enable_ai_matching,
        "status_url": f"/api/bank-rec/reconciliation/{run_id}/status",
    }), 202


@app.route("/reconciliation/<run_id>/status", methods=["GET"])
@api_decrator("poll")
def run_status(run_id: str):
    user_id = str(scoped_user_id()[0])
    status_data = get_status(run_id)
    owner_id = status_data.get("user_id")
    
    if owner_id is not None and owner_id != user_id:
        return jsonify({
            "ok": False,
            "error": "Run not found"
        }), 404

    stages = status_data.get("stages", {})
    if owner_id is None:
        _, result_service, _ = _services()
        result = result_service.get_run_for_user(
            run_id=run_id,
            user_id=user_id,
            include_records=False,
        )
        if result is None:
            return jsonify({
                "ok": False, 
                "error": "Run not found"
            }), 404
        
        return jsonify(result), 200

    if any(stage.get("state") == "failed" for stage in stages.values()):
        state = "FAILURE"
    elif all(
        stages.get(stage, {}).get("state") == "done"
        for stage in ("entry", "inputs", "matcher", "service", "results")
    ):
        state = "SUCCESS"
    elif any(stage.get("state") == "running" for stage in stages.values()):
        state = "STARTED"   
    else:
        state = "PENDING"

    payload: dict[str, Any] = {
        "run_id": run_id, 
        "state": state, 
        "stages": stages
    }
    
    if state == "FAILURE":
        payload["error"] = next(
            (
                stage.get("error")
                for stage in stages.values()
                if stage.get("state") == "failed"
            ),
            "Reconciliation failed",
        )
    elif state == "SUCCESS":
        _, result_service, _ = _services()
        result = result_service.get_run_for_user(
            run_id=run_id,
            user_id=user_id,
            include_records=False,
        )
        if result is None:
            return jsonify({"ok": False, "error": "Run not found"}), 404
        payload["result"] = result

    return jsonify(payload), 200


@app.route("/reconciliation/<run_id>", methods=["GET"])
@api_decrator("normal")
def run_result(run_id: str):
    _, result_service, _ = _services()
    result = result_service.get_run_for_user(
        run_id=run_id,
        user_id=str(scoped_user_id()[0]),
        include_records=False,
    )
    if result is None:
        return jsonify({
            "ok": False,
            "error": "Run not found",
        }), 404

    return jsonify(result), 200


@app.route("/reconciliation/<run_id>/report", methods=["POST"])
@api_decrator("heavy")
def generate_report(run_id: str):
    task = enqueue_task(
        "tasks.generate_bank_rec_report",
        kwargs={"run_id": run_id, "user_id": scoped_user_id()[0]},
    )
    
    return jsonify({
        "ok": True, 
        "task_id": task.id, 
        "status": "queued"
    }), 202


@app.route("/reconciliation/<run_id>/journal-entries/approve", methods=["POST"])
@api_decrator("normal")
def approve_journal_entries(run_id: str):
    entries = (request.get_json(silent=True) or {}).get("entries")
    if not isinstance(entries, list) or not entries:
        return jsonify({
            "ok": False, 
            "error": "entries must be a non-empty list"
        }), 400

    _, result_service, posting = _services()
    
    run = result_service.find_run(
        run_id=run_id, 
        user_id=scoped_user_id("approve")[0]
    )
    
    if run is None:
        return jsonify({
            "ok": False, 
            "error": "Run not found"
        }), 404
        
    return jsonify(posting.approve_journal_entries(
        approved_entries=entries,
        user_id=scoped_user_id("approve")[0],
        run_id=run["id"],
    )), 200


@app.route("/reconciliation/<run_id>/matches/review", methods=["POST"])
@api_decrator("normal")
def review_reconciliation_matches(run_id: str):
    entries = (request.get_json(silent=True) or {}).get("matches")
    if not isinstance(entries, list) or not entries:
        return jsonify({
            "ok": False, 
            "error": "matches must be a non-empty list"
        }), 400

    user_id = scoped_user_id("approve")[0]
    _, result_service, posting = _services()
    run = result_service.find_run(run_id=run_id, user_id=user_id)
    if run is None:
        return jsonify({
            "ok": False, 
            "error": "Run not found"
        }), 404

    result = posting.review_reconciliation_matches(
        reviewed_matches=entries,
        user_id=user_id,
        run_id=run["id"],
    )
    return jsonify(result), 200


@app.route("/previous/runs/<user_id>", methods=["GET"])
@api_decrator("normal")
def get_previous_runs(user_id: str):
    authenticated_user_id = str(scoped_user_id()[0])
    if user_id != authenticated_user_id:
        return jsonify({
            "ok": False,
            "error": "Not authorized to access these runs",
        }), 403

    try:
        limit = int(request.args.get("limit", "50"))
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        return jsonify({
            "ok": False,
            "error": "limit and offset must be integers",
        }), 400

    if not 1 <= limit <= 200 or offset < 0:
        return jsonify({
            "ok": False,
            "error": "limit must be between 1 and 200 and offset must be non-negative",
        }), 400

    _, result_service, _ = _services()
    runs = result_service.list_runs_for_user(
        user_id=authenticated_user_id,
        limit=limit,
        offset=offset,
    )
    return jsonify({
        "runs": runs,
        "limit": limit,
        "offset": offset,
    }), 200


@app.route("/previous/runs/<user_id>/<run_id>", methods=["GET"])
@api_decrator("normal")
def get_previous_run(user_id: str, run_id: str):
    authenticated_user_id = str(scoped_user_id()[0])
    if user_id != authenticated_user_id:
        return jsonify({
            "ok": False,
            "error": "Not authorized to access this run",
        }), 403

    include_records_raw = request.args.get("include_records", "true").lower()
    if include_records_raw not in {"true", "false"}:
        return jsonify({
            "ok": False,
            "error": "include_records must be true or false",
        }), 400

    _, result_service, _ = _services()
    run = result_service.get_run_for_user(
        user_id=authenticated_user_id,
        run_id=run_id,
        include_records=include_records_raw == "true",
    )
    if run is None:
        return jsonify({
            "ok": False,
            "error": "Run not found",
        }), 404

    return jsonify(run), 200


@app.route("/previous/runs/<user_id>/<run_id>", methods=["DELETE"])
@api_decrator("normal")
def delete_previous_run(user_id: str, run_id: str):
    authenticated_user_id = str(scoped_user_id()[0])
    if user_id != authenticated_user_id:
        return jsonify({
            "ok": False,
            "error": "Not authorized to delete this run",
        }), 403

    _, result_service, _ = _services()
    run = result_service.get_run_for_user(
        user_id=authenticated_user_id,
        run_id=run_id,
        include_records=False,
    )
    if run is None:
        return jsonify({
            "ok": False, 
            "error": "Run not found"
        }), 404

    public_run_id = run.get("run_id") or run_id
    processing = run.get("state") == "STARTED"
    if processing:
        try:
            request_cancel(public_run_id, authenticated_user_id)
            _revoke_run_tasks(public_run_id)
        except Exception:
            app.logger.exception("Could not stop reconciliation run %s", run_id)
            return jsonify({
                "ok": False,
                "error": "Could not stop the running reconciliation. The run was not deleted.",
            }), 503

    result = result_service.delete_run_for_user(
        user_id=authenticated_user_id,
        run_id=run_id,
        allow_processing=processing,
    )
    if result is None:
        return jsonify({
            "ok": False,
            "error": "Run not found",
        }), 404
    if not result["deleted"]:
        return jsonify({
            "ok": False,
            "error": "Could not delete the reconciliation run",
        }), 409

    return jsonify({
        "ok": True,
        "deleted": True,
        "cleanup_warnings": result["cleanup_warnings"],
    }), 200
