from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from werkzeug.datastructures import FileStorage

import app.shared.storage as storage
from service.pipeline.bill import scan_pipeline


class FakeBillPipeline:
    def __init__(self):
        self.created = []

    def create_bill(self, **kwargs):
        self.created.append(kwargs)
        return f"bill-{len(self.created)}"


def _upload(filename: str, data: bytes) -> FileStorage:
    return FileStorage(
        stream=BytesIO(data),
        filename=filename,
        content_type="application/octet-stream",
    )


def _scanner(monkeypatch, tmp_path: Path, *, max_file_bytes=1024):
    monkeypatch.setattr(storage, "storage_dir", lambda: tmp_path)
    pipeline = FakeBillPipeline()
    queued = []

    def enqueue(task_name, *, args, task_id):
        queued.append((task_name, args, task_id))
        return SimpleNamespace(id=task_id)

    scanner = scan_pipeline.ScanBill(
        pipeline,
        enqueue=enqueue,
        max_file_bytes=max_file_bytes,
    )
    return scanner, pipeline, queued


def test_process_received_bill_saves_to_shared_storage_and_queues_pipeline(
    monkeypatch, tmp_path
):
    scanner, pipeline, queued = _scanner(monkeypatch, tmp_path)
    png = b"\x89PNG\r\n\x1a\n" + b"image-bytes"

    result = scanner.process_received_bills(
        [_upload("../../invoice.png", png)],
        user_id="user-1",
        direction="input",
        business_gstin="27ABCDE1234F1Z5",
        business_profile_id="profile-1",
    )

    assert len(result["accepted"]) == 1
    assert result["rejected"] == []
    item = result["accepted"][0]
    saved_path = Path(pipeline.created[0]["source_file"])
    assert saved_path.parent == tmp_path / "bill-scans"
    assert saved_path.read_bytes() == png
    assert pipeline.created[0]["user_id"] == "user-1"
    assert pipeline.created[0]["business_profile_id"] == "profile-1"
    assert item["bill_id"] == item["task_id"] == "bill-1"
    assert queued == [("tasks.process_bills", ["bill-1", "27ABCDE1234F1Z5"], "bill-1")]


def test_invalid_signature_is_rejected_without_storing_or_queueing(
    monkeypatch, tmp_path
):
    scanner, pipeline, queued = _scanner(monkeypatch, tmp_path)
    result = scanner.process_received_bills(
        [_upload("bill.jpg", b"\x89PNG\r\n\x1a\nnot-a-jpeg")],
        user_id="user-1",
        direction="output",
        business_gstin=None,
        business_profile_id=None,
    )

    assert result["accepted"] == []
    assert "does not match" in result["rejected"][0]["error"]
    assert pipeline.created == []
    assert queued == []
    assert list(tmp_path.rglob("*")) == []


def test_oversized_scanned_file_is_rejected_during_streaming(
    monkeypatch, tmp_path
):
    scanner, pipeline, queued = _scanner(monkeypatch, tmp_path, max_file_bytes=12)
    png = b"\x89PNG\r\n\x1a\n" + b"larger-than-limit"
    result = scanner.process_received_bills(
        [_upload("bill.png", png)],
        user_id="user-1",
        direction="input",
        business_gstin=None,
        business_profile_id=None,
    )

    assert result["accepted"] == []
    assert "12-byte file limit" in result["rejected"][0]["error"]
    assert pipeline.created == []
    assert queued == []
    assert not any(path.is_file() for path in tmp_path.rglob("*"))


def test_batch_keeps_valid_bill_when_another_upload_is_invalid(
    monkeypatch, tmp_path
):
    scanner, pipeline, queued = _scanner(monkeypatch, tmp_path)
    result = scanner.process_received_bills(
        [
            _upload("good.png", b"\x89PNG\r\n\x1a\nimage"),
            _upload("empty.pdf", b""),
        ],
        user_id="user-1",
        direction="input",
        business_gstin=None,
        business_profile_id=None,
    )

    assert [item["bill_id"] for item in result["accepted"]] == ["bill-1"]
    assert result["rejected"][0]["filename"] == "empty.pdf"
    assert "empty" in result["rejected"][0]["error"]
    assert len(pipeline.created) == 1
    assert len(queued) == 1


def test_process_stored_bill_removes_inbox_file_after_processing(
    monkeypatch, tmp_path
):
    scanner, pipeline, queued = _scanner(monkeypatch, tmp_path)
    file_ref = "bill-scan-inbox/session-1/upload-1"
    png = b"\x89PNG\r\n\x1a\n" + b"image-bytes"
    storage.save_stream(file_ref, BytesIO(png))

    result = scanner.process_stored_bills(
        [{"file_ref": file_ref, "filename": "invoice.png"}],
        user_id="user-1",
        direction="input",
        business_gstin=None,
        business_profile_id=None,
    )

    assert result["accepted"][0]["bill_id"] == "bill-1"
    assert not storage.resolve(file_ref).exists()
    assert Path(pipeline.created[0]["source_file"]).read_bytes() == png
    assert len(queued) == 1
