"""Check the protected source tools with an isolated local journal."""

from unittest.mock import Mock
from uuid import uuid4

import pytest

from notebooklm_tools.core.errors import SourceMutationUnconfirmed
from notebooklm_tools.core.exceptions import SourceProcessingError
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
    confirm_profile = {"profile": "automation", "source": "environment"}
    monkeypatch.setattr(profiles, "get_active_profile", lambda: confirm_profile)
    monkeypatch.setattr(
        profiles,
        "list_profiles",
        lambda: [{"name": "automation", "email": "automation@example.test"}],
    )
    fake = Mock()
    fake._profile_name = "automation"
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
    client.add_text_source.side_effect = SourceProcessingError(SOURCE_ID)
    result = sources.source_add(NOTEBOOK_ID, "text", text="Example", wait=True)
    assert result["receipt"]["outcome"] == "unknown"
    assert result["receipt"]["result"] == {"source_id": SOURCE_ID, "stage": "wait_ready"}
