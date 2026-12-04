"""Tests for MCP chat tool wrappers."""

import asyncio
import inspect
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from notebooklm_tools.core.client import NotebookLMClient
from notebooklm_tools.mcp.tools import chat as chat_tools
from notebooklm_tools.mcp.tools import chats as history_tools
from notebooklm_tools.services.errors import ServiceError


def test_notebook_query_is_async_for_cancellable_dispatch():
    assert inspect.iscoroutinefunction(chat_tools.notebook_query)


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True], ids=["sync", "background"])
async def test_fresh_chat_is_available_before_the_server_lists_it(monkeypatch, background):
    client = NotebookLMClient(cookies={"test": "cookie"}, csrf_token="test")
    notebook_id = "nb-source"
    other_notebook = "nb-other"
    conversation_id = "server-assigned-conversation-id"
    question = "What is the relay code?"
    answer = "The relay code is ORCHID-719."
    post = MagicMock()
    rpc = MagicMock(return_value=[])
    note = MagicMock(return_value={"id": "test-note"})
    notebooks = [
        SimpleNamespace(id=notebook_id, title="Test notebook"),
        SimpleNamespace(id=other_notebook, title="Other notebook"),
    ]
    monkeypatch.setattr(client, "list_notebooks", lambda: notebooks)
    monkeypatch.setattr(client, "create_note", note)
    monkeypatch.setattr(client, "_call_rpc", rpc)
    monkeypatch.setattr(client, "_parse_query_response", lambda _: (answer, {}, conversation_id))
    http = MagicMock()
    http.return_value.__enter__.return_value.post = post
    monkeypatch.setattr("notebooklm_tools.core.conversation._httpx.Client", http)
    monkeypatch.setattr(chat_tools, "get_client", lambda: client)
    monkeypatch.setattr(history_tools, "get_client", lambda: client)
    load_client = MagicMock(side_effect=AssertionError("Use the active MCP client."))
    monkeypatch.setattr(history_tools.chats, "_get_client", load_client)

    args = (notebook_id, question)
    options = {"source_ids": ["source-id"], "new_conversation": True}
    if background:
        ticket = chat_tools.notebook_query_start(*args, **options)
        async with asyncio.timeout(2):
            while True:
                result = chat_tools.notebook_query_status(ticket["query_id"])
                if result["status"] != "in_progress":
                    break
                await asyncio.sleep(0.01)
        assert result["status"] == "completed"
        result = result["result"]
    else:
        result = await chat_tools.notebook_query(*args, **options)
        assert result["status"] == "success"
    assert result["conversation_id"] == conversation_id
    assert result["answer"] == answer

    assert history_tools.chat_list(notebook_id)["sessions"] == [
        {
            "conversation_id": conversation_id,
            "is_active": True,
            "turn_count": 1,
            "preview": question,
        }
    ]
    assert history_tools.chat_get(notebook_id)["transcript"] == [
        {"turn": 1, "query": question, "answer": answer}
    ]
    assert answer in history_tools.chat_export(notebook_id, conversation_id)["content"]
    assert history_tools.chat_save_to_note(notebook_id, conversation_id, turn=1)["note_id"] == (
        "test-note"
    )
    note.assert_called_once()
    assert note.call_args.args[0] == notebook_id
    assert answer in note.call_args.args[1]
    assert history_tools.chat_list(other_notebook)["sessions"] == []
    rpc.reset_mock()
    assert history_tools.chat_get(other_notebook, conversation_id)["transcript"] == []
    assert history_tools.chat_save_to_note(other_notebook, conversation_id)["status"] == "error"
    rpc.assert_not_called()
    note.assert_called_once()
    load_client.assert_not_called()
    post.assert_called_once()

    client._cache_conversation_turn(
        "older-backed-id", "Old question", "Old answer", notebook_id=notebook_id
    )
    client._cache_conversation_turn(conversation_id, "Follow-up", answer, notebook_id=notebook_id)
    rpc.return_value = [[["older-backed-id"]]]
    for _ in range(2):
        sessions = history_tools.chat_list(notebook_id)["sessions"]
        assert [s["conversation_id"] for s in sessions] == [conversation_id, "older-backed-id"]


@pytest.mark.asyncio
async def test_notebook_query_cancellation_does_not_wait_for_worker(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_query(*args, **kwargs):
        started.set()
        release.wait()
        finished.set()
        return {
            "answer": "done",
            "conversation_id": None,
            "sources_used": [],
            "citations": {},
            "references": [],
        }

    monkeypatch.setattr(chat_tools, "get_client", lambda: object())
    monkeypatch.setattr(chat_tools.chat_service, "query", slow_query)

    task = asyncio.create_task(chat_tools.notebook_query("nb-123", "question"))
    assert await asyncio.to_thread(started.wait, 1.0)

    started_at = time.monotonic()
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started_at < 0.5
        assert not finished.is_set()
    finally:
        release.set()

    assert await asyncio.to_thread(finished.wait, 1.0)


@pytest.mark.asyncio
async def test_notebook_query_returns_structured_service_error(monkeypatch):
    monkeypatch.setattr(chat_tools, "get_client", lambda: object())

    def rejected_query(*args, **kwargs):
        raise ServiceError(
            "provider rejected query",
            user_message="The query request is invalid.",
            hint="Check the source IDs.",
            debug_code="query_invalid_argument",
            category="invalid_argument",
            provider_code=3,
            retryable=False,
            suggested_action="check_query_arguments",
        )

    monkeypatch.setattr(chat_tools.chat_service, "query", rejected_query)

    result = await chat_tools.notebook_query("nb-123", "question")

    assert result["status"] == "error"
    assert result["error"] == "The query request is invalid."
    assert result["hint"] == "Check the source IDs."
    assert result["error_details"] == {
        "category": "invalid_argument",
        "provider_code": 3,
        "retryable": False,
        "suggested_action": "check_query_arguments",
        "debug_code": "query_invalid_argument",
    }


@pytest.mark.asyncio
async def test_notebook_query_accepts_string_source_ids_at_mcp_boundary(monkeypatch):
    from notebooklm_tools.mcp.server import mcp

    seen = {}

    def query(*args, **kwargs):
        seen.update(kwargs)
        return {"answer": "ok"}

    monkeypatch.setattr(chat_tools, "get_client", lambda: object())
    monkeypatch.setattr(chat_tools.chat_service, "query", query)

    result = await mcp.call_tool(
        "notebook_query",
        {"notebook_id": "nb-123", "query": "question", "source_ids": "src-1,src-2"},
    )

    assert result.structured_content == {"status": "success", "answer": "ok"}
    assert seen["source_ids"] == ["src-1", "src-2"]


def test_notebook_query_start_returns_structured_capacity_error(monkeypatch):
    monkeypatch.setattr(chat_tools, "get_client", lambda: object())

    def saturated_query_start(*args, **kwargs):
        raise ServiceError(
            "Async query limit reached (8/8)",
            user_message="Too many async notebook queries are already running (8/8).",
            hint="Poll existing query IDs and retry after one finishes.",
            category="resource_exhausted",
            retryable=True,
            suggested_action="poll_existing_queries",
        )

    monkeypatch.setattr(chat_tools.chat_service, "query_start", saturated_query_start)

    result = chat_tools.notebook_query_start("nb-123", "question")

    assert result["status"] == "error"
    assert result["error_details"] == {
        "category": "resource_exhausted",
        "retryable": True,
        "suggested_action": "poll_existing_queries",
    }


@pytest.mark.asyncio
async def test_notebook_query_returns_structured_timeout_error(monkeypatch):
    client = MagicMock()
    client.query.side_effect = httpx.ReadTimeout("The read operation timed out")
    monkeypatch.setattr(chat_tools, "get_client", lambda: client)

    result = await chat_tools.notebook_query(
        "nb-123", "question", source_ids=["src-1"], timeout=45.0
    )

    assert result["status"] == "error"
    assert result["error"] == ("NotebookLM did not respond within the configured query timeout.")
    assert result["hint"] == "Retry with a longer timeout, such as 180 seconds."
    assert result["error_details"] == {
        "category": "deadline_exceeded",
        "retryable": True,
        "suggested_action": "retry_with_longer_timeout",
        "debug_code": "query_deadline_exceeded",
    }
