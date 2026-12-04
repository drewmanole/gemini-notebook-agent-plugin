"""Check the protected source tools with an isolated local journal."""

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from notebooklm_tools.core.errors import SourceMutationUnconfirmed
from notebooklm_tools.core.exceptions import FileValidationError, SourceProcessingError
from notebooklm_tools.core.sources import SourceMixin
from notebooklm_tools.mcp.tools import source_catalogue, sources
from notebooklm_tools.services import profiles

NOTEBOOK_ID = "11111111-1111-4111-8111-111111111111"
SOURCE_ID = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path))
    monkeypatch.setenv("NOTEBOOKLM_CODEX_PLUGIN_PROFILE", "automation")
    monkeypatch.delenv("NOTEBOOKLM_ALLOWED_FILE_DIRS", raising=False)
    (tmp_path / "plugin.toml").write_text(
        f"[sources]\nallowed_file_dirs = [{json.dumps(str(tmp_path))}]\n",
        encoding="utf-8",
    )
    confirm_profile = {"profile": "automation", "source": "environment"}
    monkeypatch.setattr(profiles, "get_active_profile", lambda: confirm_profile)
    monkeypatch.setattr(
        profiles,
        "list_profiles",
        lambda: [{"name": "automation", "email": "automation@example.test"}],
    )
    fake = Mock()
    fake._profile_name = "automation"
    fake._expected_account = "automation@example.test"
    fake.get_notebook.return_value = [["Test book", [], NOTEBOOK_ID]]
    fake.get_notebook_sources_with_types.side_effect = lambda *args, **kwargs: (
        SourceMixin.get_notebook_sources_with_types(fake, *args, **kwargs)
    )
    monkeypatch.setattr(sources, "get_client", lambda: fake)
    monkeypatch.setattr(source_catalogue, "get_client", lambda: fake)
    return fake


def test_lost_pdf_response_reuses_the_receipt_and_reconciles_by_id(client, tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nExample PDF.\n")
    operation_id = str(uuid4())

    def lose_response(_notebook, _path, *, on_registered, strict, expected_sha256, **_kwargs):
        assert strict and expected_sha256
        on_registered(SOURCE_ID)
        raise SourceMutationUnconfirmed("upload_finalize", SOURCE_ID)

    client.add_file.side_effect = lose_response
    request = {"source_type": "file", "file_path": str(path), "operation_id": operation_id}
    first = sources.source_add(NOTEBOOK_ID, **request)
    second = sources.source_add(NOTEBOOK_ID, **request, wait=True)
    assert first["status"] == second["status"] == "error"
    assert first["receipt"] == second["receipt"]
    assert first["receipt"]["result"] == {"source_id": SOURCE_ID, "stage": "upload_finalize"}
    assert client.add_file.call_count == 1

    client.get_notebook.return_value = [
        ["Test book", [[["different-id"], path.name, [], [None, 2]]], NOTEBOOK_ID]
    ]
    assert source_catalogue.operations_reconcile(NOTEBOOK_ID, operation_id)["observation"] == {
        "status": "not_found",
    }
    client.get_notebook.return_value = [
        ["Test book", [[[SOURCE_ID], path.name, [], [None, 1]]], NOTEBOOK_ID]
    ]
    observed = source_catalogue.operations_reconcile(NOTEBOOK_ID, operation_id)
    assert observed["receipt"] == first["receipt"]
    assert observed["observation"]["source"]["processing_status"] == 1
    client.get_notebook.return_value[0][2] = str(uuid4())
    assert source_catalogue.operations_reconcile(NOTEBOOK_ID, operation_id)["status"] == "error"
    assert client.add_file.call_count == 1


def test_batch_keeps_receipts_and_stops_after_an_uncertain_item(client, tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nExample PDF.\n")
    items = [
        {"source_type": "text", "text": "Test source", "operation_id": str(uuid4())},
        {"source_type": "file", "file_path": str(path), "operation_id": str(uuid4())},
        {"source_type": "url", "url": "https://example.test/source", "operation_id": str(uuid4())},
    ]
    client.add_text_source.return_value = {"id": SOURCE_ID, "title": "Pasted Text"}
    client.add_file.side_effect = SourceMutationUnconfirmed("registration")
    first = source_catalogue.library_import(NOTEBOOK_ID, items)
    assert first["status"] == "partial"
    assert [receipt["outcome"] for receipt in first["items"]] == ["ok", "unknown", "not_attempted"]
    assert source_catalogue.library_import(NOTEBOOK_ID, items) == first

    replay = sources.source_add(
        NOTEBOOK_ID, "text", text=items[0]["text"], operation_id=items[0]["operation_id"], wait=True
    )
    assert replay["receipt"] == first["items"][0]
    assert replay["ready"] is False
    assert client.add_text_source.call_count == client.add_file.call_count == 1
    client.add_url_source.assert_not_called()


def test_failed_processing_keeps_the_source_id(client):
    identifier = str(uuid4())
    client.add_text_source.return_value = {"id": SOURCE_ID, "title": "Example"}

    def fail_processing(*_args, **_kwargs):
        saved = source_catalogue.operations_get(NOTEBOOK_ID, identifier)["receipt"]
        assert saved["outcome"] == "ok"
        assert saved["result"]["source_id"] == SOURCE_ID
        raise SourceProcessingError(SOURCE_ID)

    client.wait_for_source_ready.side_effect = fail_processing
    request = {"text": "Example", "operation_id": identifier, "wait": True}
    result = sources.source_add(NOTEBOOK_ID, "text", **request)
    assert result["status"] == "success"
    assert not result["ready"]
    assert result["receipt"]["result"] == {
        "source_id": SOURCE_ID,
        "stage": "complete",
        "processing_status": "failed",
    }
    assert sources.source_add(NOTEBOOK_ID, "text", **request)["receipt"] == result["receipt"]
    client.add_text_source.assert_called_once()
    client.wait_for_source_ready.assert_called_once()


def test_changed_file_before_dispatch_has_a_not_sent_receipt(client, tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nExample PDF.\n")
    client.add_file.side_effect = FileValidationError("The file has changed.")
    request = {"file_path": str(path), "operation_id": str(uuid4())}
    first = sources.source_add(NOTEBOOK_ID, "file", **request)
    assert first["status"] == "error"
    assert first["receipt"]["outcome"] == "not_sent"
    assert first["receipt"]["result"]["reason_code"] == "file_unavailable_or_changed"
    assert sources.source_add(NOTEBOOK_ID, "file", **request) == first
    client.add_file.assert_called_once()


def test_file_admission_checks_roots_and_contents_before_write(client, tmp_path):
    (tmp_path / "plugin.toml").write_text("[sources]\n", encoding="utf-8")
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nExample PDF.\n")
    request = {"file_path": str(path), "operation_id": str(uuid4())}
    assert sources.source_add(NOTEBOOK_ID, "file", **request)["status"] == "error"
    assert (
        source_catalogue.library_import(NOTEBOOK_ID, [{**request, "source_type": "file"}])["status"]
        == "error"
    )

    (tmp_path / "plugin.toml").write_text(
        f"[sources]\nallowed_file_dirs = [{json.dumps(str(tmp_path))}]\n",
        encoding="utf-8",
    )
    path.write_bytes(b"")
    assert sources.source_add(NOTEBOOK_ID, "file", **request)["status"] == "error"
    assert source_catalogue.operations_list(NOTEBOOK_ID)["operations"] == []
    client.add_file.assert_not_called()


def test_guarded_url_list_requires_ids_and_reuses_saved_results(client, tmp_path):
    (tmp_path / "plugin.toml").write_text('[sources]\nurl_rpc = "v2"\n', encoding="utf-8")
    urls = [
        "https://example.test/accepted",
        "https://example.test/unknown",
        "https://example.test/unsent",
    ]
    ids = [str(uuid4()) for _ in urls]
    assert sources.source_add(NOTEBOOK_ID, "url", url=urls[0])["status"] == "error"
    assert sources.source_add(NOTEBOOK_ID, "url", urls=urls)["status"] == "error"
    assert (
        sources.source_add(NOTEBOOK_ID, "url", urls=[urls[0], "invalid"], operation_ids=ids[:2])[
            "status"
        ]
        == "error"
    )
    client.add_url_source.assert_not_called()

    client.add_url_source.side_effect = [
        {"id": SOURCE_ID, "title": "Accepted"},
        SourceMutationUnconfirmed("source_add", reason_code="authentication_required"),
    ]
    result = sources.source_add(NOTEBOOK_ID, "url", urls=urls, operation_ids=ids)
    assert result["status"] == "partial"
    assert [item["outcome"] for item in result["receipts"]] == ["ok", "unknown", "not_attempted"]
    assert result["receipts"][1]["result"]["reason_code"] == "authentication_required"
    replay = sources.source_add(NOTEBOOK_ID, "url", urls=urls, operation_ids=ids)
    assert replay["receipts"] == result["receipts"]
    assert client.add_url_source.call_count == 2
    assert {call.kwargs["url_rpc_version"] for call in client.add_url_source.call_args_list} == {
        "v2"
    }


def test_unknown_rename_does_not_change_accepted_upload_or_repeat_on_replay(client, tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nExample PDF.\n")
    identifier = str(uuid4())
    client.add_file.return_value = {"id": SOURCE_ID, "title": path.name}

    def fail_rename(*_args, **_kwargs):
        saved = source_catalogue.operations_get(NOTEBOOK_ID, identifier)["receipt"]
        assert saved["result"]["title_status"] == "unconfirmed"
        raise SourceMutationUnconfirmed("rename", SOURCE_ID)

    client.rename_source.side_effect = fail_rename
    request = {"file_path": str(path), "title": "New title", "operation_id": identifier}
    first = sources.source_add(NOTEBOOK_ID, "file", **request)
    assert first["receipt"]["outcome"] == "ok"
    assert first["title_status"] == "unconfirmed"
    assert first["title"] == path.name
    assert sources.source_add(NOTEBOOK_ID, "file", **request)["receipt"] == first["receipt"]
    client.add_file.assert_called_once()
    client.rename_source.assert_called_once_with(NOTEBOOK_ID, SOURCE_ID, "New title", strict=True)
