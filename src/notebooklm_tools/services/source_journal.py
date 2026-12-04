"""Keep source write receipts without storing request contents."""

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict
from uuid import UUID

from .errors import ConflictError, NotFoundError, ServiceError, ValidationError


class SourceWriteUncertain(ServiceError):
    """The request can have changed the notebook."""

    def __init__(self, stage: str, source_id: str | None = None, *, reason_code: str | None = None):
        super().__init__(
            "The source write result is unknown.",
            retryable=False,
            suggested_action="Check the operation receipt before a new write.",
        )
        self.stage = stage
        self.source_id = source_id
        self.reason_code = reason_code


class SourceWriteNotSent(ServiceError):
    """A local check stopped the request before the first write."""

    def __init__(self, reason_code: str):
        super().__init__(
            "A local check stopped the source write.",
            retryable=False,
            suggested_action="Correct the local input and use a new operation ID.",
        )
        self.reason_code = reason_code


class SourceJournalUnavailable(ServiceError):
    """The journal cannot make a durable reservation or receipt."""

    def __init__(self):
        super().__init__("The source operation journal is unavailable.", retryable=False)


class SourceReceiptResult(TypedDict):
    source_id: NotRequired[str]
    stage: NotRequired[str]
    reason_code: NotRequired[str]
    processing_status: NotRequired[str]
    title_status: NotRequired[str]


SourceOutcome = Literal[
    "ok", "unknown", "not_sent", "not_attempted", "journal_unavailable", "conflict"
]


class SourceReceipt(TypedDict):
    operation_id: str
    action: Literal["source_add"]
    outcome: SourceOutcome
    result: NotRequired[SourceReceiptResult]


class ReceiptPage(TypedDict):
    operations: list[SourceReceipt]
    next_before: str | None


class SourceObservation(TypedDict):
    status: Literal["present", "not_found", "unknown_source_id"]
    source: NotRequired[dict[str, object]]


class SourceReconciliation(TypedDict):
    receipt: SourceReceipt
    observation: SourceObservation


def request_digest(value: object) -> str:
    """Make a hash of canonical JSON data."""
    data = json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(data.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class SourceScope:
    """A profile, expected account, and resolved notebook ID."""

    profile: str
    account: str
    notebook_id: str

    def digest(self) -> str:
        if not all(
            isinstance(value, str) and value.strip()
            for value in (self.profile, self.account, self.notebook_id)
        ):
            raise ValidationError("Set the profile, account, and notebook ID for the write.")
        return request_digest([self.profile, self.account.strip().casefold(), self.notebook_id])


def validate_operation_id(value: str) -> str:
    """Require the UUID that the caller must reuse to check the same write."""
    if isinstance(value, str) and len(value) == 36:
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise ValidationError("Supply a canonical UUID as the operation ID.")


def receipt(
    operation_id: str,
    outcome: SourceOutcome,
    *,
    source_id: str | None = None,
    stage: str | None = None,
    reason_code: str | None = None,
    processing_status: str | None = None,
    title_status: str | None = None,
) -> SourceReceipt:
    result: SourceReceiptResult = {}
    if source_id:
        result["source_id"] = source_id
    if stage:
        result["stage"] = stage
    if reason_code:
        result["reason_code"] = reason_code
    if processing_status:
        result["processing_status"] = processing_status
    if title_status:
        result["title_status"] = title_status
    value: SourceReceipt = {
        "operation_id": operation_id,
        "action": "source_add",
        "outcome": outcome,
    }
    if result:
        value["result"] = result
    return value


_SCHEMA_VERSION = 1
_SELECT = (
    "SELECT id, scope, fingerprint, outcome, source_id, stage, reason_code,"
    " processing_status, title_status FROM source_operations"
)
_CREATE = """
    CREATE TABLE source_operations (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'unknown', 'not_sent')),
        source_id TEXT,
        stage TEXT NOT NULL,
        reason_code TEXT,
        processing_status TEXT,
        title_status TEXT
    )
"""


class SourceJournal:
    """Reserve operation IDs across processes before a source write."""

    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent = self.path.parent.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or not self._private(parent)
                or self.path.is_symlink()
            ):
                raise SourceJournalUnavailable()
            flags = (
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            )
            fd = os.open(self.path, flags, 0o600)
            try:
                existing = os.fstat(fd)
                if not stat.S_ISREG(existing.st_mode) or not self._private(existing):
                    raise SourceJournalUnavailable()
            finally:
                os.close(fd)

            connection = sqlite3.connect(self.path)
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA synchronous = FULL")
                self._initialize_schema(connection)
                with connection:
                    yield connection
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            raise SourceJournalUnavailable() from None

    @staticmethod
    def _initialize_schema(connection: sqlite3.Connection) -> None:
        if connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION:
            return

        with connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == _SCHEMA_VERSION:
                return
            if version != 0:
                raise SourceJournalUnavailable()

            previous = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'source_operations'"
            ).fetchone()
            if previous is not None:
                connection.execute("ALTER TABLE source_operations RENAME TO source_operations_v0")
            connection.execute(_CREATE)
            if previous is not None:
                connection.execute("""
                    INSERT INTO source_operations (rowid, id, scope, fingerprint, outcome, source_id, stage)
                    SELECT rowid, id, scope, fingerprint, outcome, source_id, stage
                    FROM source_operations_v0
                """)
                connection.execute("DROP TABLE source_operations_v0")
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @staticmethod
    def _private(info: os.stat_result) -> bool:
        if not hasattr(os, "getuid"):
            return True
        return info.st_uid == os.getuid() and not (info.st_mode & 0o077)

    @staticmethod
    def _receipt(row: sqlite3.Row) -> SourceReceipt:
        return receipt(
            row["id"],
            row["outcome"],
            source_id=row["source_id"],
            stage=row["stage"],
            reason_code=row["reason_code"],
            processing_status=row["processing_status"],
            title_status=row["title_status"],
        )

    @staticmethod
    def _same_request(row: sqlite3.Row, scope: str, fingerprint: str) -> None:
        if row["scope"] != scope or row["fingerprint"] != fingerprint:
            raise ConflictError("The operation ID belongs to a different request.", retryable=False)

    def get(self, scope: SourceScope, operation_id: str) -> SourceReceipt | None:
        identifier = validate_operation_id(operation_id)
        scope_id = scope.digest()
        with self._database() as db:
            row = db.execute(
                _SELECT + " WHERE id = ? AND scope = ?", (identifier, scope_id)
            ).fetchone()
        return self._receipt(row) if row is not None else None

    def check_request(
        self, scope: SourceScope, operation_id: str, request: Mapping[str, object]
    ) -> SourceReceipt | None:
        scope_id = scope.digest()
        fingerprint = request_digest(dict(request))
        identifier = validate_operation_id(operation_id)
        with self._database() as db:
            row = db.execute(_SELECT + " WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            return None
        self._same_request(row, scope_id, fingerprint)
        return self._receipt(row)

    def list(
        self,
        scope: SourceScope,
        *,
        limit: int = 50,
        before: str | None = None,
        unfinished_only: bool = False,
    ) -> ReceiptPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValidationError("Use a journal page size from 1 to 100.")
        scope_id = scope.digest()
        with self._database() as db:
            cursor = None
            if before is not None:
                cursor = db.execute(
                    "SELECT rowid FROM source_operations WHERE id = ? AND scope = ?",
                    (validate_operation_id(before), scope_id),
                ).fetchone()
                if cursor is None:
                    raise ValidationError("The journal cursor was not found.")
            rowid = cursor[0] if cursor is not None else None
            rows = db.execute(
                _SELECT + " WHERE scope = ? AND (? IS NULL OR rowid < ?)"
                " AND (NOT ? OR outcome = 'unknown') ORDER BY rowid DESC LIMIT ?",
                (scope_id, rowid, rowid, unfinished_only, limit + 1),
            ).fetchall()
        return {
            "operations": [self._receipt(row) for row in rows[:limit]],
            "next_before": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def run(
        self,
        scope: SourceScope,
        operation_id: str,
        request: Mapping[str, object],
        send: Callable[[Callable[[str], None]], Mapping[str, object]],
    ) -> SourceReceipt:
        identifier = validate_operation_id(operation_id)
        scope_id = scope.digest()
        fingerprint = request_digest(dict(request))
        with self._database() as db:
            inserted = db.execute(
                "INSERT INTO source_operations (id, scope, fingerprint, outcome, stage)"
                " VALUES (?, ?, ?, 'unknown', 'reserved') ON CONFLICT(id) DO NOTHING",
                (identifier, scope_id, fingerprint),
            ).rowcount
            if not inserted:
                previous = db.execute(_SELECT + " WHERE id = ?", (identifier,)).fetchone()
                if previous is None:
                    raise SourceJournalUnavailable()
                self._same_request(previous, scope_id, fingerprint)
                return self._receipt(previous)

        source_id: str | None = None
        outcome: Literal["ok", "unknown", "not_sent"] = "unknown"
        stage = "dispatch"
        reason_code = None

        def checkpoint(registered_id: str) -> None:
            nonlocal source_id, stage
            source_id, stage = registered_id, "registered"
            with self._database() as db:
                db.execute(
                    "UPDATE source_operations SET source_id = ?, stage = ? WHERE id = ?",
                    (source_id, stage, identifier),
                )

        try:
            result = send(checkpoint)
            returned_id = result.get("source_id")
            if (
                isinstance(returned_id, str)
                and returned_id
                and (source_id is None or returned_id == source_id)
            ):
                source_id, outcome, stage = returned_id, "ok", "complete"
        except SourceWriteUncertain as error:
            source_id, stage = source_id or error.source_id, error.stage
            reason_code = error.reason_code
        except SourceWriteNotSent as error:
            if source_id is None:
                outcome, stage, reason_code = "not_sent", "pre_dispatch", error.reason_code
        except (ServiceError, OSError):
            # A generic error cannot establish whether the provider committed a write.
            pass

        try:
            with self._database() as db:
                db.execute(
                    "UPDATE source_operations SET outcome = ?, source_id = ?, stage = ?,"
                    " reason_code = ? WHERE id = ?",
                    (outcome, source_id, stage, reason_code, identifier),
                )
        except SourceJournalUnavailable:
            return receipt(
                identifier,
                "unknown",
                source_id=source_id,
                stage=stage,
                reason_code="journal_unavailable",
            )
        return receipt(
            identifier, outcome, source_id=source_id, stage=stage, reason_code=reason_code
        )

    def record_observation(
        self,
        scope: SourceScope,
        operation_id: str,
        *,
        processing_status: str | None = None,
        title_status: str | None = None,
    ) -> SourceReceipt:
        """Record the status of an accepted write."""
        identifier = validate_operation_id(operation_id)
        scope_id = scope.digest()
        with self._database() as db:
            changed = db.execute(
                "UPDATE source_operations SET processing_status = COALESCE(?, processing_status),"
                " title_status = COALESCE(?, title_status)"
                " WHERE id = ? AND scope = ? AND outcome = 'ok'",
                (processing_status, title_status, identifier, scope_id),
            ).rowcount
            if not changed:
                raise ConflictError("No accepted source write matches the operation ID.")
            saved = db.execute(_SELECT + " WHERE id = ?", (identifier,)).fetchone()
            if saved is None:
                raise SourceJournalUnavailable()
        return self._receipt(saved)

    def reconcile(
        self,
        scope: SourceScope,
        operation_id: str,
        list_sources: Callable[[], Iterable[Mapping[str, object]]],
    ) -> SourceReconciliation:
        saved = self.get(scope, operation_id)
        if saved is None:
            raise NotFoundError("The source operation was not found.")
        source_id = saved.get("result", {}).get("source_id")
        if source_id is None:
            return {"receipt": saved, "observation": {"status": "unknown_source_id"}}
        observed = next(
            (source for source in list_sources() if source.get("id") == source_id), None
        )
        if observed is None:
            return {"receipt": saved, "observation": {"status": "not_found"}}
        return {"receipt": saved, "observation": {"status": "present", "source": dict(observed)}}
