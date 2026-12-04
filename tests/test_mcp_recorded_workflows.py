"""Check protected workflow calls with an isolated source journal."""

from importlib import import_module
from unittest.mock import Mock
from uuid import uuid4

import pytest

from notebooklm_tools.core.errors import SourceMutationUnconfirmed
from notebooklm_tools.mcp.tools import batch, pipeline
from notebooklm_tools.services import profiles

batch_tool = import_module("notebooklm_tools.mcp.tools.batch")
pipeline_tool = import_module("notebooklm_tools.mcp.tools.pipeline")
pipeline_service = import_module("notebooklm_tools.services.pipeline")

NOTEBOOKS = [
    "11111111-1111-4111-8111-111111111111",
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333",
]
SOURCE_ID = "44444444-4444-4444-8444-444444444444"
URL = "https://example.test/source"


def _client(notebook_ids=NOTEBOOKS):
    client = Mock(_profile_name="automation", _expected_account="automation@example.test")
    client.list_notebooks.return_value = [
        Mock(id=notebook_id, title=notebook_id, is_owned=True, is_shared=False)
        for notebook_id in notebook_ids
    ]
    client.add_url_source.return_value = {"id": SOURCE_ID, "title": "Source"}
    client.add_text_source.return_value = {"id": SOURCE_ID, "title": "Pasted Text"}
    return client


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path))
    monkeypatch.setenv("NOTEBOOKLM_CODEX_PLUGIN_PROFILE", "automation")
    monkeypatch.setattr(
        profiles, "get_active_profile", lambda: {"profile": "automation", "source": "environment"}
    )
    client = _client(NOTEBOOKS[:2])
    monkeypatch.setattr(batch_tool, "get_client", lambda: client)
    monkeypatch.setattr(pipeline_tool, "get_client", lambda: client)
    return client


def _text_step(text):
    return {"action": "source_add", "params": {"type": "text", "text": text}}


def _new_pipeline(*steps):
    assert pipeline(action="create", pipeline_name="source-test", steps=list(steps))["status"] == (
        "success"
    )
    return {
        "action": "run",
        "pipeline_name": "source-test",
        "notebook_id": NOTEBOOKS[0],
        "operation_id": str(uuid4()),
    }


def test_batch_requires_an_operation_id_before_contacting_google(client):
    result = batch(action="add_source", source_url=URL, all=True)

    assert result["status"] == "error"
    client.list_notebooks.assert_not_called()
    client.add_url_source.assert_not_called()


def test_batch_reuses_receipts_and_checks_the_whole_target_selection(client, monkeypatch):
    args = {
        "action": "add_source",
        "source_url": URL,
        "all": True,
        "operation_id": str(uuid4()),
    }
    first = batch(**args)

    fresh_client = _client([NOTEBOOKS[1], NOTEBOOKS[0]])
    monkeypatch.setattr(batch_tool, "get_client", lambda: fresh_client)
    replay = batch(**args)

    assert first["status"] == replay["status"] == "success"
    receipts = [item["receipt"] for item in first["items"]]
    assert receipts == [item["receipt"] for item in replay["items"]]
    assert receipts[0]["operation_id"] == args["operation_id"]
    assert len({item["operation_id"] for item in receipts}) == 2
    assert client.add_url_source.call_count == 2
    fresh_client.add_url_source.assert_not_called()

    assert batch(**{**args, "source_url": f"{URL}/other"})["status"] == "error"
    fresh_client.list_notebooks.return_value = _client().list_notebooks.return_value
    assert batch(**args)["status"] == "error"
    fresh_client.add_url_source.assert_not_called()


def test_batch_stops_after_an_unconfirmed_source_and_preserves_its_receipt(client):
    client.list_notebooks.return_value = _client().list_notebooks.return_value
    client.add_url_source.side_effect = [
        {"id": SOURCE_ID, "title": "Source"},
        SourceMutationUnconfirmed("source_add"),
    ]
    args = {
        "action": "add_source",
        "source_url": URL,
        "notebook_names": ",".join(NOTEBOOKS),
        "operation_id": str(uuid4()),
    }

    first = batch(**args)
    replay = batch(**args)

    assert first["status"] == replay["status"] == "partial"
    receipts = [item["receipt"] for item in first["items"]]
    assert [item["outcome"] for item in receipts] == ["ok", "unknown", "not_attempted"]
    assert receipts == [item["receipt"] for item in replay["items"]]
    assert [call.args[0] for call in client.add_url_source.call_args_list] == NOTEBOOKS[:2]


def test_pipeline_reuses_receipts_and_checks_the_whole_definition(client, monkeypatch):
    first_step = _text_step("First source")
    args = _new_pipeline(first_step)
    first = pipeline(**args)

    fresh_client = _client()
    monkeypatch.setattr(pipeline_tool, "get_client", lambda: fresh_client)
    replay = pipeline(**args)

    assert first["status"] == replay["status"] == "success"
    assert first["steps"][0]["receipt"] == replay["steps"][0]["receipt"]
    assert first["steps"][0]["receipt"]["operation_id"] == args["operation_id"]
    client.add_text_source.assert_called_once()
    fresh_client.add_text_source.assert_not_called()

    _new_pipeline(first_step, _text_step("Added step with the same run ID"))
    assert pipeline(**args)["status"] == "error"
    _new_pipeline(first_step)
    assert pipeline(**{**args, "notebook_id": NOTEBOOKS[1]})["status"] == "error"
    fresh_client.add_text_source.assert_not_called()


def test_pipeline_stops_after_an_unconfirmed_source(client, monkeypatch):
    generate = Mock()
    monkeypatch.setattr(pipeline_service.studio_service, "create_artifact", generate)
    client.add_text_source.side_effect = SourceMutationUnconfirmed("source_add")
    args = _new_pipeline(_text_step("Source"), {"action": "studio_create"})

    first = pipeline(**args, confirm=True)
    replay = pipeline(**args, confirm=True)

    assert first["status"] == replay["status"] == "partial"
    assert len(first["steps"]) == len(replay["steps"]) == 1
    assert first["steps"][0]["receipt"]["outcome"] == "unknown"
    assert first["steps"][0]["receipt"] == replay["steps"][0]["receipt"]
    client.add_text_source.assert_called_once()
    generate.assert_not_called()


def test_pipeline_stops_a_mixed_replay_before_other_writes(client, monkeypatch):
    generate = Mock(return_value={"artifact_id": SOURCE_ID})
    monkeypatch.setattr(pipeline_service.studio_service, "create_artifact", generate)
    args = _new_pipeline(_text_step("Source"), {"action": "studio_create"})

    assert pipeline(**args)["status"] == "error"
    client.add_text_source.assert_not_called()
    generate.assert_not_called()

    first = pipeline(**args, confirm=True)
    replay = pipeline(**args, confirm=True)

    assert first["status"] == "success"
    assert replay["status"] == "partial"
    assert len(replay["steps"]) == 1
    assert replay["steps"][0]["receipt"] == first["steps"][0]["receipt"]
    client.add_text_source.assert_called_once()
    generate.assert_called_once()


@pytest.mark.parametrize("action", ["notebook_create", "notebook_delete", "studio_create"])
def test_protected_pipeline_requires_the_source_before_other_writes(client, action):
    args = _new_pipeline({"action": action}, _text_step("Source"))

    assert pipeline(**args, confirm=True)["status"] == "error"
    client.add_text_source.assert_not_called()
    assert client.mock_calls == []


def test_protected_batch_studio_requires_approval_before_contacting_google(client):
    result = batch(action="studio", all=True)

    assert result["status"] == "error"
    client.list_notebooks.assert_not_called()
