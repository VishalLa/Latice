from __future__ import annotations

import os
import sys

from entry_point.ocr.bills._ocr import get_ocr
from entry_point.ocr.ledger._ocr import get_ledger_ocr


def main() -> None:
    print("Initializing bill OCR...", flush=True)
    get_ocr()

    print("Initializing ledger OCR...", flush=True)
    get_ledger_ocr()

    celery_command = sys.argv[1:] or [
        "celery",
        "-A",
        "entry_point.celery_app:celery_app",
        "worker",
        "-Q",
        "entry_point.queue,ocr.queue",
        "-n",
        "entry@%h",
        "-c",
        os.getenv("ENTRY_CONCURRENCY", "2"),
        "--max-tasks-per-child=50",
        "--loglevel=info",
    ]

    print("Starting entry-point Celery worker...", flush=True)
    os.execvp(celery_command[0], celery_command)


if __name__ == "__main__":
    main()
