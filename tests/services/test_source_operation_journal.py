"""Check source write receipts, catalogue comparison, and mixed imports."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from threading import Barrier, Event
from uuid import uuid4

import pytest

from notebooklm_tools.services.errors import ConflictError, ValidationError
from notebooklm_tools.services.source_journal import (
    SourceJournal,
    SourceJournalUnavailable,
    SourceScope,
    SourceWriteNotSent,
    SourceWriteUncertain,
    request_digest,
)
from notebooklm_tools.services.source_library import (
    compare_catalogue,
    import_catalogue,
    prepare_source,
)


@pytest.fixture
def journal(tmp_path):
    return SourceJournal(tmp_path / "operations" / "journal.sqlite3")


@pytest.fixture
def scope():
    return SourceScope("automation", "test@example.test", "notebook-a")


def no_write(*_args):
    pytest.fail("The test must not dispatch a write.")


def test_reserved_operation_survives_process_loss(journal, scope):
    operation_id = str(uuid4())
    parameters = {"text": "test source body to exclude from the journal"}
    restarted = SourceJournal(journal.path)

    def write(checkpoint):
        assert restarted.get(scope, operation_id)["result"] == {"stage": "reserved"}
        checkpoint("source-123")
        assert restarted.get(scope, operation_id)["result"] == {
            "source_id": "source-123",
            "stage": "registered",
        }
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        journal.run(scope, operation_id, parameters, write)
    saved = restarted.run(scope, operation_id, parameters, no_write)
    assert saved["outcome"] == "unknown"
    assert saved["result"] == {"source_id": "source-123", "stage": "registered"}
    assert parameters["text"].encode() not in restarted.path.read_bytes()


def test_migration_preserves_receipts_and_order_for_concurrent_readers(journal, scope):
    accepted_id, unknown_id = str(uuid4()), str(uuid4())
    request = {"text": "Legacy source"}
    journal.path.parent.mkdir(mode=0o700)
    journal.path.touch(mode=0o600)
    with closing(sqlite3.connect(journal.path)) as db, db:
        db.execute("""
            CREATE TABLE source_operations (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'unknown')),
                source_id TEXT,
                stage TEXT NOT NULL
            )
        """)
        db.executemany(
            "INSERT INTO source_operations (rowid, id, scope, fingerprint, outcome, source_id, stage)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    2,
                    accepted_id,
                    scope.digest(),
                    request_digest(request),
                    "ok",
                    "source-123",
                    "complete",
                ),
                (7, unknown_id, scope.digest(), request_digest(request), "unknown", None, "input"),
            ],
        )

    readers = Barrier(2)

    def reopen(operation_id):
        readers.wait(timeout=5)
        return SourceJournal(journal.path).run(scope, operation_id, request, no_write)

    with ThreadPoolExecutor(max_workers=2) as executor:
        accepted, unknown = executor.map(reopen, (accepted_id, unknown_id))
    assert accepted["outcome"] == "ok"
    assert accepted["result"] == {"source_id": "source-123", "stage": "complete"}
    assert unknown["outcome"] == "unknown"
    assert unknown["result"] == {"stage": "input"}
    assert journal.list(scope, limit=1)["next_before"] == unknown_id
    assert journal.list(scope, before=unknown_id)["operations"] == [accepted]
    with closing(sqlite3.connect(journal.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT rowid FROM source_operations ORDER BY rowid").fetchall() == [
            (2,),
            (7,),
        ]


def test_pre_dispatch_rejection_persists_without_enabling_replay(journal, scope):
    operation_id = str(uuid4())
    request = {"source_type": "file"}

    def reject(_checkpoint):
        raise SourceWriteNotSent("file_changed")

    result = journal.run(scope, operation_id, request, reject)
    assert result["outcome"] == "not_sent"
    assert result["result"] == {"stage": "pre_dispatch", "reason_code": "file_changed"}
    restarted = SourceJournal(journal.path)
    assert restarted.run(scope, operation_id, request, no_write) == result
    assert restarted.list(scope, unfinished_only=True)["operations"] == []


def test_registration_cannot_be_reported_as_not_sent(journal, scope):
    def inconsistent_failure(checkpoint):
        checkpoint("source-123")
        raise SourceWriteNotSent("file_changed")

    result = journal.run(scope, str(uuid4()), {"source_type": "file"}, inconsistent_failure)
    assert result["outcome"] == "unknown"
    assert result["result"] == {"source_id": "source-123", "stage": "registered"}


def test_observation_preserves_acceptance_and_is_available_after_reopen(journal, scope):
    operation_id, unknown_id = str(uuid4()), str(uuid4())
    request = {"source_type": "text"}
    journal.run(scope, operation_id, request, lambda _: {"source_id": "source-123"})
    journal.run(scope, unknown_id, request, lambda _: {})
    journal.record_observation(scope, operation_id, processing_status="ready")
    updated = journal.record_observation(scope, operation_id, title_status="renamed")
    assert updated["outcome"] == "ok"
    assert updated["result"] == {
        "source_id": "source-123",
        "stage": "complete",
        "processing_status": "ready",
        "title_status": "renamed",
    }
    assert SourceJournal(journal.path).run(scope, operation_id, request, no_write) == updated
    with pytest.raises(ConflictError):
        journal.record_observation(scope, unknown_id, processing_status="ready")
    with pytest.raises(ConflictError):
        other = SourceScope(scope.profile, scope.account, "other-notebook")
        journal.record_observation(other, operation_id, processing_status="failed")
    assert journal.get(scope, operation_id) == updated


def test_reconcile_reads_exact_source_and_keeps_the_receipt(journal, scope):
    operation_id = str(uuid4())

    def interrupted(checkpoint):
        checkpoint("source-a")
        raise SourceWriteUncertain("upload_finalize", reason_code="request_failed")

    saved = journal.run(scope, operation_id, {"source_type": "file"}, interrupted)
    assert saved["outcome"] == "unknown"
    assert saved["result"] == {
        "source_id": "source-a",
        "stage": "upload_finalize",
        "reason_code": "request_failed",
    }
    assert journal.reconcile(scope, operation_id, lambda: [{"id": "source-b"}])["observation"] == {
        "status": "not_found",
    }
    outcome = journal.reconcile(
        scope, operation_id, lambda: [{"id": "source-a", "status": "processing"}]
    )
    assert outcome == {
        "receipt": saved,
        "observation": {"status": "present", "source": {"id": "source-a", "status": "processing"}},
    }
    assert journal.get(scope, operation_id) == saved


def test_scope_and_request_binding_and_paging(journal, scope):
    operation_id, next_id = str(uuid4()), str(uuid4())
    journal.run(scope, operation_id, {"text": "test-a"}, lambda _: {"source_id": "source-a"})
    journal.run(scope, next_id, {"text": "test-b"}, lambda _: {})

    first = journal.list(scope, limit=1)
    assert first["next_before"] == next_id
    assert first["operations"][0]["outcome"] == "unknown"
    assert journal.list(scope, before=next_id)["operations"][0]["operation_id"] == operation_id
    assert [
        item["operation_id"] for item in journal.list(scope, unfinished_only=True)["operations"]
    ] == [next_id]
    assert journal.reconcile(scope, next_id, no_write)["observation"] == {
        "status": "unknown_source_id"
    }

    for other_scope in (
        SourceScope("automation", "test@example.test", "notebook-b"),
        SourceScope("automation", "other@example.test", "notebook-a"),
        SourceScope("other", "test@example.test", "notebook-a"),
    ):
        assert journal.get(other_scope, operation_id) is None
        assert journal.list(other_scope)["operations"] == []
        with pytest.raises(ConflictError):
            journal.run(other_scope, operation_id, {"text": "test-a"}, no_write)
    with pytest.raises(ConflictError):
        journal.run(scope, operation_id, {"text": "changed"}, no_write)


def test_concurrent_process_cannot_dispatch_a_reserved_operation(journal, scope):
    operation_id = str(uuid4())
    parameters = {"source_type": "file"}
    entered, finish = Event(), Event()

    def write(checkpoint):
        checkpoint("known-source")
        entered.set()
        assert finish.wait(timeout=5)
        return {"source_id": "known-source"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(journal.run, scope, operation_id, parameters, write)
        try:
            assert entered.wait(timeout=5)
            other = SourceJournal(journal.path).run(scope, operation_id, parameters, no_write)
            assert other["outcome"] == "unknown"
            assert other["result"]["source_id"] == "known-source"
        finally:
            finish.set()
        assert task.result(timeout=5)["outcome"] == "ok"


def test_refuse_a_symlink_journal_before_dispatch(tmp_path, journal, scope):
    original = tmp_path / "elsewhere"
    original.write_text("Do not open this file.", encoding="utf-8")
    journal.path.parent.mkdir(mode=0o700)
    journal.path.symlink_to(original)
    with pytest.raises(SourceJournalUnavailable):
        journal.run(scope, str(uuid4()), {"text": "new content"}, no_write)
    assert original.read_text(encoding="utf-8") == "Do not open this file."


def test_compare_catalogue_reports_exact_url_matches_and_uncertain_file_names():
    sources = [
        {"id": "source-a", "title": "report.pdf"},
        {"id": "source-b", "title": "report.pdf", "url": "https://example.com/page?x=1&y=2"},
        {"id": "source-c", "title": "minutes.pdf"},
    ]
    comparison = compare_catalogue(
        [
            {"source_id": "source-b"},
            {"url": "HTTPS://EXAMPLE.COM:443/page?x=1&y=2#heading"},
            {"url": "https://example.com/page?y=2&x=1"},
            {"filename": "report.pdf"},
            {"filename": "minutes.pdf"},
            {"filename": "none.pdf"},
        ],
        sources,
    )
    assert [item["status"] for item in comparison["matches"]] == [
        "matched",
        "matched",
        "missing",
        "ambiguous",
        "possible_match",
        "missing",
    ]
    assert comparison["matches"][1]["sources"] == [sources[1]]


def test_import_stops_at_the_first_unknown_and_keeps_preexisting_receipts(journal, scope, tmp_path):
    pdf = tmp_path / "plan.pdf"
    pdf.write_bytes(b"%PDF-1.7\nexample")
    text_id, file_id, url_id = str(uuid4()), str(uuid4()), str(uuid4())
    text = {"operation_id": text_id, "source_type": "text", "text": "test"}
    file = {"operation_id": file_id, "source_type": "file", "file_path": str(pdf)}
    url = {"operation_id": url_id, "source_type": "url", "url": "https://example.test/download"}
    calls = []

    def write(options, checkpoint):
        kind = options["source_type"]
        calls.append(kind)
        if kind == "file":
            assert options["expected_sha256"] == prepare_source(file)[0]["expected_sha256"]
            checkpoint("file-id")
            raise SourceWriteUncertain("upload_finalize")
        return {"source_id": f"{kind}-id"}

    def run(identifier, options, parameters):
        return journal.run(scope, identifier, parameters, partial(write, options))

    prior = import_catalogue(journal, scope, [url], run)["items"][0]
    result = import_catalogue(journal, scope, [text, file, url], run)["items"]
    assert calls == ["url", "text", "file"]
    assert [item["outcome"] for item in result] == ["ok", "unknown", "ok"]
    assert result[-1] == prior
    assert result[1]["result"] == {"source_id": "file-id", "stage": "upload_finalize"}
    restarted = SourceJournal(journal.path)

    def replay(identifier, _options, parameters):
        return restarted.run(scope, identifier, parameters, no_write)

    assert import_catalogue(restarted, scope, [text, file, url], replay)["items"] == result

    unattempted_url = {**url, "operation_id": str(uuid4())}
    blocked = import_catalogue(restarted, scope, [file, unattempted_url], replay)["items"]
    assert [item["outcome"] for item in blocked] == ["unknown", "not_attempted"]
    assert journal.get(scope, unattempted_url["operation_id"]) is None


def test_import_validates_all_items_before_writing(journal, scope, tmp_path):
    pdf = tmp_path / "not-a-pdf.pdf"
    pdf.write_text("hello", encoding="utf-8")
    first = {"operation_id": str(uuid4()), "source_type": "text", "text": "test"}
    invalid = {"operation_id": str(uuid4()), "source_type": "file", "file_path": str(pdf)}
    with pytest.raises(ValidationError):
        import_catalogue(journal, scope, [first, invalid], no_write)
    assert journal.get(scope, first["operation_id"]) is None
