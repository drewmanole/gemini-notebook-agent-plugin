"""Test source writes with a local HTTP transport that records every request."""

import hashlib
import json

import httpx
import pytest

from notebooklm_tools.core.errors import SourceMutationUnconfirmed
from notebooklm_tools.core.exceptions import FileValidationError
from notebooklm_tools.core.sources import SourceMixin

NOTEBOOK_ID = "11111111-1111-4111-8111-111111111111"
SOURCE_ID = "22222222-2222-4222-8222-222222222222"
PDF_BYTES = b"%PDF-1.4\nExample PDF bytes.\n"
GOOGLE_UPLOAD_URL = "https://notebook.google.com/upload/_/?upload_id=example-session"


class UploadTransport:
    """Record the request before a simulated failure or a valid response."""

    def __init__(self):
        self.requests = []
        self.error_stage = None
        self.error_status = None
        self.rpc_error = None
        self.upload_url = GOOGLE_UPLOAD_URL
        self.registration_result = [[[[SOURCE_ID]]]]
        self.finalize_status = "final"

    def __call__(self, request):
        assert request.method == "POST"
        rpc_id = request.url.params.get("rpcids")
        header = request.headers.get("x-goog-upload-command")
        stages = {"start": "upload_start", "upload, finalize": "upload_finalize"}
        stage = stages.get(header, "registration" if rpc_id == "o4cbdc" else "source_add")
        self.requests.append((stage, request.read()))
        if stage == self.error_stage:
            if self.error_status is None:
                raise httpx.ReadTimeout("Response lost after request body", request=request)
            return httpx.Response(
                self.error_status,
                headers={"Location": GOOGLE_UPLOAD_URL} if self.error_status == 307 else {},
            )
        if header == "start":
            return httpx.Response(200, headers={"x-goog-upload-url": self.upload_url})
        if header == "upload, finalize":
            return httpx.Response(200, headers={"x-goog-upload-status": self.finalize_status})
        result = (
            self.registration_result if stage == "registration" else [[[[SOURCE_ID], "Example"]]]
        )
        error = [self.rpc_error] if self.rpc_error else None
        frame = [["wrb.fr", rpc_id, json.dumps(result), None, None, error]]
        return httpx.Response(200, text=")]}'\n" + json.dumps(frame))

    @property
    def stages(self):
        return [stage for stage, _ in self.requests]


@pytest.fixture
def guarded_client(monkeypatch):
    transport = UploadTransport()
    mock_transport = httpx.MockTransport(transport)
    http_client = httpx.Client

    def make_client(**kwargs):
        kwargs.setdefault("follow_redirects", True)
        return http_client(transport=mock_transport, **kwargs)

    with make_client(follow_redirects=True) as rpc_client:
        client = SourceMixin(cookies={"test-cookie": "synthetic"}, csrf_token="test")
        client._client = rpc_client
        monkeypatch.setattr("notebooklm_tools.core.sources.httpx.Client", make_client)

        def fail_auth_refresh():
            pytest.fail("The guarded source call attempted authentication recovery.")

        monkeypatch.setattr(client, "_refresh_auth_tokens", fail_auth_refresh)
        yield client, transport


@pytest.mark.parametrize("error_status", [None, 403, 502, 307])
@pytest.mark.parametrize(
    ("error_stage", "expected_stages", "expected_id"),
    [
        ("registration", ["registration"], None),
        ("upload_start", ["registration", "upload_start"], SOURCE_ID),
        ("upload_finalize", ["registration", "upload_start", "upload_finalize"], SOURCE_ID),
    ],
)
def test_guarded_file_upload_keeps_stage_without_replay(
    tmp_path,
    guarded_client,
    error_stage,
    expected_stages,
    expected_id,
    error_status,
):
    client, transport = guarded_client
    transport.error_stage = error_stage
    transport.error_status = error_status
    file_path = tmp_path / "example.pdf"
    file_path.write_bytes(PDF_BYTES)
    checkpoint = []

    with pytest.raises(SourceMutationUnconfirmed) as caught:
        client.add_file(NOTEBOOK_ID, file_path, strict=True, on_registered=checkpoint.append)

    assert caught.value.stage == error_stage
    assert caught.value.source_id == expected_id
    assert transport.stages == expected_stages
    assert checkpoint == ([SOURCE_ID] if expected_id else [])


@pytest.mark.parametrize("result", [[["accepted"]], [[SOURCE_ID, "a-different-id"]]])
def test_guarded_registration_requires_one_source_id(tmp_path, guarded_client, result):
    client, transport = guarded_client
    transport.registration_result = result
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    with pytest.raises(SourceMutationUnconfirmed, match="registration") as caught:
        client.add_file(NOTEBOOK_ID, path, strict=True)

    assert caught.value.source_id is None
    assert transport.stages == ["registration"]


def test_guarded_upload_keeps_source_id_when_google_reports_an_active_session(
    tmp_path, guarded_client
):
    client, transport = guarded_client
    transport.finalize_status = "active"
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    with pytest.raises(SourceMutationUnconfirmed, match="upload_finalize") as caught:
        client.add_file(NOTEBOOK_ID, path, strict=True)

    assert caught.value.source_id == SOURCE_ID
    assert transport.stages == ["registration", "upload_start", "upload_finalize"]


def test_guarded_upload_does_not_send_bytes_to_an_unexpected_host(tmp_path, guarded_client):
    client, transport = guarded_client
    transport.upload_url = "https://example.test/upload/_/?upload_id=example-session"
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    with pytest.raises(SourceMutationUnconfirmed, match="upload_start") as caught:
        client.add_file(NOTEBOOK_ID, path, strict=True)

    assert caught.value.source_id == SOURCE_ID
    assert transport.stages == ["registration", "upload_start"]


def test_guarded_upload_uses_checked_bytes_when_the_original_changes(tmp_path, guarded_client):
    client, transport = guarded_client
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    def checkpoint(source_id):
        assert source_id == SOURCE_ID
        assert transport.stages == ["registration"]
        path.write_bytes(b"%PDF-1.4\nDifferent bytes.\n")

    result = client.add_file(
        NOTEBOOK_ID,
        path,
        strict=True,
        on_registered=checkpoint,
        expected_sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
    )

    assert result == {"id": SOURCE_ID, "title": "example.pdf"}
    assert transport.requests[-1] == ("upload_finalize", PDF_BYTES)


def test_guarded_upload_rejects_changed_file_before_registration(tmp_path, guarded_client):
    client, transport = guarded_client
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    with pytest.raises(FileValidationError, match="changed"):
        client.add_file(NOTEBOOK_ID, path, strict=True, expected_sha256="a" * 64)

    assert transport.requests == []


def test_guarded_upload_stops_when_registration_cannot_be_saved(tmp_path, guarded_client):
    client, transport = guarded_client
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)

    def checkpoint(_source_id):
        raise RuntimeError("Synthetic local storage failure")

    with pytest.raises(SourceMutationUnconfirmed, match="registration") as caught:
        client.add_file(NOTEBOOK_ID, path, strict=True, on_registered=checkpoint)

    assert caught.value.source_id == SOURCE_ID
    assert transport.stages == ["registration"]


@pytest.mark.parametrize(
    ("method", "arguments", "rpc_error"),
    [
        ("add_url_source", ["https://example.test/info"], 3),
        ("add_url_sources", [["https://example.test/info"]], 3),
        ("add_text_source", ["  Example text.  "], 9),
        ("add_drive_source", ["example-document", "Example"], 3),
        ("add_text_source", ["Example text."], 16),
    ],
)
def test_guarded_source_rpc_does_not_send_a_fallback(guarded_client, method, arguments, rpc_error):
    client, transport = guarded_client
    transport.rpc_error = rpc_error

    with pytest.raises(SourceMutationUnconfirmed, match="source_add"):
        getattr(client, method)(NOTEBOOK_ID, *arguments, strict=True)

    assert transport.stages == ["source_add"]
