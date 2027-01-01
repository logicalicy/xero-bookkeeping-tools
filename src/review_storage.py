"""Local review checkpoints behind LangGraph's checkpointer contract."""

import hashlib
import os
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver

DEFAULT_DB = Path(__file__).resolve().parent.parent / ".audit-state" / "checkpoints.sqlite3"


def private_file(path: Path) -> int:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def exclusive_file(path: Path, *, blocking: bool = True):
    descriptor = private_file(path)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(descriptor)


def review_thread(tenant: str, invoice: str) -> str:
    return hashlib.sha256(f"{tenant}:{invoice}".encode()).hexdigest()


class ReviewStorage:
    def __init__(self, dry_run: bool):
        self.dry_run = dry_run
        self._payers: dict[str, str] = {}
        self._connection: sqlite3.Connection | None = None
        backend = os.environ.get("XERO_AUDIT_CHECKPOINT_BACKEND", "sqlite").strip().lower()
        if backend != "sqlite":
            raise ValueError("XERO_AUDIT_CHECKPOINT_BACKEND must be sqlite.")
        self.path = Path(os.environ.get("XERO_AUDIT_CHECKPOINT_PATH", str(DEFAULT_DB))).expanduser().resolve()

    @contextmanager
    def open(self):
        if self.dry_run:
            yield InMemorySaver()
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(private_file(self.path))
        with (
            closing(sqlite3.connect(self.path, check_same_thread=False, timeout=30)) as connection,
            closing(sqlite3.connect(self.path, check_same_thread=False, timeout=30)) as payer_connection,
        ):
            mode = payer_connection.execute("PRAGMA journal_mode=WAL").fetchone()
            if not mode or mode[0].lower() != "wal":
                raise ValueError("The review database requires SQLite WAL mode. Use a supported local checkpoint path.")
            payer_connection.execute(
                "CREATE TABLE IF NOT EXISTS review_payers "
                "(thread_id TEXT PRIMARY KEY, payer TEXT NOT NULL, confirmed_at TEXT NOT NULL)"
            )
            payer_connection.commit()
            self._connection = payer_connection
            saver: BaseCheckpointSaver = SqliteSaver(connection)
            try:
                yield saver
            finally:
                self._connection = None

    def payer(self, thread_id: str) -> str:
        if self.dry_run:
            return self._payers.get(thread_id, "")
        row = self._connection.execute(
            "SELECT payer FROM review_payers WHERE thread_id = ?", (thread_id,),
        ).fetchone()
        return row[0] if row else ""

    def remember_payer(self, thread_id: str, payer: str) -> None:
        if payer not in {"company", "personal", "unpaid", "unknown"}:
            raise ValueError("Choose a valid payer.")
        if self.dry_run:
            self._payers[thread_id] = payer
            return
        with self._connection:
            self._connection.execute(
                "INSERT INTO review_payers (thread_id, payer, confirmed_at) VALUES (?, ?, ?) "
                "ON CONFLICT(thread_id) DO UPDATE SET payer = excluded.payer, confirmed_at = excluded.confirmed_at",
                (thread_id, payer, datetime.now(UTC).isoformat()),
            )

    @contextmanager
    def _lock(self, thread_id: str):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.{thread_id}.lock")
        from errno import EACCES, EAGAIN

        locked = False
        try:
            with exclusive_file(lock_path, blocking=False):
                locked = True
                yield
        except OSError as exc:
            if locked or exc.errno not in {EACCES, EAGAIN}:
                raise
            raise ValueError("There is already an active review for this item.") from None

    def lock(self, thread_id: str):
        return nullcontext() if self.dry_run else self._lock(thread_id)
