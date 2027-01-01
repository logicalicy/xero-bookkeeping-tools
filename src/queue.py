"""Flagged records for human review, stored in the existing local JSON queue."""

import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .review_storage import exclusive_file
from .validators.base import ValidationResult

QUEUE_PATH = Path(__file__).parent.parent / "queue.json"


def _load() -> list[dict]:
    try:
        with QUEUE_PATH.open() as file:
            return json.load(file)
    except FileNotFoundError:
        return []


@contextmanager
def _edit():
    lock_path = QUEUE_PATH.with_suffix(".json.lock")
    with exclusive_file(lock_path):
        items = _load()
        before = json.dumps(items, default=str)
        yield items
        if json.dumps(items, default=str) == before:
            return
        path = None
        try:
            with NamedTemporaryFile(mode="w", dir=QUEUE_PATH.parent, prefix=".queue-", delete=False) as temporary:
                path = Path(temporary.name)
                json.dump(items, temporary, indent=2, default=str)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(path, QUEUE_PATH)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)


def enqueue(result: ValidationResult, ai_suggestions: dict | None = None) -> None:
    with _edit() as items:
        if any(item["id"] == result.record_id for item in items):
            return
        items.append({
            "id": result.record_id,
            "type": result.record_type,
            "ref": result.record_ref,
            "queued_at": datetime.now(UTC).isoformat(),
            "approved": None,
            "issues": [
                {
                    "code": issue.code,
                    "severity": issue.severity,
                    "message": issue.message,
                    "field": issue.field,
                    "suggested_value": issue.suggested_value,
                }
                for issue in result.issues
            ],
            "ai_suggestions": ai_suggestions or {},
        })


def list_pending() -> list[dict]:
    return [item for item in _load() if item["approved"] is None]


def _set_reviewed(record_id: str, accepted: bool) -> None:
    with _edit() as items:
        for item in items:
            if item["id"] == record_id:
                item["approved"] = accepted


def approve(record_id: str) -> None:
    _set_reviewed(record_id, True)


def reject(record_id: str) -> None:
    _set_reviewed(record_id, False)


def clear_approved() -> int:
    with _edit() as items:
        before = len(items)
        items[:] = [item for item in items if item["approved"] is not True]
        return before - len(items)
