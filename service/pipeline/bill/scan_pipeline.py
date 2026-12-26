from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, Callable
from uuid import uuid4

from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

import app.shared.storage as storage


_ALLOWED_SIGNATURES = {
    ".jpg": lambda header: header.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda header: header.startswith(b"\xff\xd8\xff"),
    ".png": lambda header: header.startswith(b"\x89PNG\r\n\x1a\n"),
    ".pdf": lambda header: header.startswith(b"%PDF-"),
}
_ALLOWED_EXTENSIONS = frozenset(_ALLOWED_SIGNATURES)
_MAX_SCAN_FILE_BYTES = 50 * 1024 * 1024
MAX_SCAN_FILES = 20


class InvalidScannedBill(ValueError):
    """An uploaded phone scan failed validation."""


class _LimitedReader:
    """Enforce a byte limit while streaming an upload into shared storage."""

    def __init__(self, stream: BinaryIO, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self._bytes_read
        requested = remaining + 1 if size < 0 else min(size, remaining + 1)
        chunk = self._stream.read(requested)
        self._bytes_read += len(chunk)
        if self._bytes_read > self._max_bytes:
            raise InvalidScannedBill(
                f"Scanned bill exceeds the {self._max_bytes}-byte file limit."
            )
        return chunk


def stage_received_upload(uploaded_file: FileStorage, file_ref: str) -> None:
    """Write an upload to a temporary shared-storage ref with a strict size cap."""
    if not file_ref.startswith("bill-scan-inbox/"):
        raise ValueError("scan upload must use the bill-scan inbox")
    content_length = uploaded_file.content_length
    if content_length is not None and content_length > _MAX_SCAN_FILE_BYTES:
        raise InvalidScannedBill(
            f"Scanned bill exceeds the {_MAX_SCAN_FILE_BYTES}-byte file limit."
        )
    storage.save_stream(
        file_ref,
        _LimitedReader(uploaded_file.stream, _MAX_SCAN_FILE_BYTES),
    )


class ScanBill:
    """Validate phone-scanned bills, persist them, and queue existing processing."""

    def __init__(
        self,
        bill_pipeline: Any | None,
        *,
        enqueue: Callable[..., Any] | None = None,
        max_file_bytes: int = _MAX_SCAN_FILE_BYTES,
        max_files: int = MAX_SCAN_FILES,
    ) -> None:
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        if max_files < 1:
            raise ValueError("max_files must be positive")

        if bill_pipeline is None or enqueue is None:
            from service.client import ServiceClient, enqueue_task

            if bill_pipeline is None:
                bill_pipeline = ServiceClient("run_bill")
            if enqueue is None:
                enqueue = enqueue_task

        self.bill_pipeline = bill_pipeline
        self._enqueue = enqueue
        self._max_file_bytes = max_file_bytes
        self._max_files = max_files

    def validate_file(self, uploaded_file: FileStorage) -> str:
        """Validate the filename, extension, size, and file signature."""
        filename = secure_filename(uploaded_file.filename or "")
        if not filename:
            raise InvalidScannedBill("Scanned bill must have a valid filename.")

        extension = Path(filename).suffix.lower()
        if extension not in _ALLOWED_EXTENSIONS:
            raise InvalidScannedBill(
                "Scanned bill must be a PNG, JPG, JPEG, or PDF file."
            )

        content_length = uploaded_file.content_length
        if content_length is not None and content_length > self._max_file_bytes:
            raise InvalidScannedBill(
                "Scanned bill exceeds the configured file size limit."
            )

        stream = uploaded_file.stream
        try:
            stream.seek(0)
            header = stream.read(8)
            stream.seek(0)
        except (AttributeError, OSError, ValueError) as exc:
            raise InvalidScannedBill(
                "Scanned bill upload must be a readable file."
            ) from exc

        if not header:
            raise InvalidScannedBill("Scanned bill file is empty.")
        if not _ALLOWED_SIGNATURES[extension](header):
            raise InvalidScannedBill(
                "Scanned bill content does not match its file extension."
            )

        return filename

    def process_received_bills(
        self,
        uploaded_files: Iterable[FileStorage],
        *,
        user_id: str,
        direction: str,
        business_gstin: str | None,
        business_profile_id: str | None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Save scanned bill files and queue one existing bill task per file.

        The caller must pass the owner and business details from an already
        authenticated and verified scan session.
        """
        if not user_id or not user_id.strip():
            raise ValueError("user_id is required")
        if direction not in {"input", "output"}:
            raise ValueError("direction must be 'input' or 'output'")

        files = list(uploaded_files)
        if not files:
            raise ValueError("At least one scanned bill file is required.")
        if len(files) > self._max_files:
            raise ValueError(f"A scan session can upload at most {self._max_files} bills.")

        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for uploaded_file in files:
            original_name = uploaded_file.filename or ""
            try:
                safe_name = self.validate_file(uploaded_file)
                source_path = self._save_file(uploaded_file, safe_name)
            except InvalidScannedBill as exc:
                rejected.append({"filename": original_name, "error": str(exc)})
                continue

            bill_id: str | None = None
            try:
                bill_id = self.bill_pipeline.create_bill(
                    user_id=user_id,
                    direction=direction,
                    source_file=str(source_path),
                    business_gstin=business_gstin,
                    business_profile_id=business_profile_id,
                )
            finally:
                if not bill_id:
                    source_path.unlink(missing_ok=True)

            if not bill_id:
                raise RuntimeError("Bill pipeline did not return a bill ID.")

            task = self._enqueue(
                "tasks.process_bills",
                args=[bill_id, business_gstin],
                task_id=bill_id,
            )
            accepted.append({
                "filename": safe_name,
                "bill_id": bill_id,
                "task_id": getattr(task, "id", bill_id),
                "status_url": f"/api/pipeline/bills/{bill_id}/status",
            })

        return {
            "accepted": accepted, 
            "rejected": rejected
        }

    def process_stored_bills(
        self,
        uploads: Iterable[Mapping[str, str]],
        *,
        user_id: str,
        direction: str,
        business_gstin: str | None,
        business_profile_id: str | None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Validate staged shared-storage uploads and process them in the worker."""
        file_refs: list[str] = []
        staged_uploads: list[Mapping[str, str]] = []
        try:
            for upload in uploads:
                file_ref = upload.get("file_ref")
                filename = upload.get("filename")
                if (
                    not isinstance(file_ref, str)
                    or not file_ref.startswith("bill-scan-inbox/")
                    or not isinstance(filename, str)
                ):
                    raise ValueError("invalid staged scan upload")
                storage.resolve(file_ref)
                file_refs.append(file_ref)
                staged_uploads.append(upload)

            if len(staged_uploads) > self._max_files:
                raise ValueError(
                    f"A scan session can upload at most {self._max_files} bills."
                )

            rejected: list[dict[str, Any]] = []
            with ExitStack() as streams:
                file_storages: list[FileStorage] = []
                for upload in staged_uploads:
                    file_ref = upload["file_ref"]
                    filename = upload["filename"]
                    path = storage.resolve(file_ref)
                    try:
                        stream = streams.enter_context(path.open("rb"))
                    except FileNotFoundError:
                        rejected.append({
                            "filename": filename,
                            "error": "Staged scan upload was not found.",
                        })
                        continue
                    file_storages.append(FileStorage(
                        stream=stream,
                        filename=filename,
                        content_length=path.stat().st_size,
                    ))

                if file_storages:
                    result = self.process_received_bills(
                        file_storages,
                        user_id=user_id,
                        direction=direction,
                        business_gstin=business_gstin,
                        business_profile_id=business_profile_id,
                    )
                else:
                    result = {"accepted": [], "rejected": []}
            result["rejected"] = rejected + result["rejected"]
            return result
        finally:
            for file_ref in file_refs:
                storage.resolve(file_ref).unlink(missing_ok=True)

    def _save_file(self, uploaded_file: FileStorage, filename: str) -> Path:
        file_ref = f"bill-scans/{uuid4().hex}_{filename}"
        storage.save_stream(
            file_ref,
            _LimitedReader(uploaded_file.stream, self._max_file_bytes),
        )
        return storage.resolve(file_ref)


    