"""Test source writes with a local HTTP transport that records every request."""

import hashlib
import json
import os

import httpx
import pytest

from notebooklm_tools.core.errors import RPCError, SourceMutationUnconfirmed
from notebooklm_tools.core.exceptions import FileValidationError
from notebooklm_tools.core.sources import SourceMixin, open_source_file

NOTEBOOK_ID = "11111111-1111-4111-8111-111111111111"
SOURCE_ID = "22222222-2222-4222-8222-222222222222"
OTHER_SOURCE_ID = "33333333-3333-4333-8333-333333333333"
PDF_BYTES = b"%PDF-1.4\nExample PDF bytes.\n"
GOOGLE_UPLOAD_URL = "https://notebook.google.com/upload/_/?upload_id=example-session"


class UploadTransport:
    """Record the request before a simulated failure or a valid response."""

    def __init__(self):
        self.requests = []
        self.rpc_ids = []
        self.error_stage = None
        self.error_status = None
        self.rpc_error = None
        self.upload_url = GOOGLE_UPLOAD_URL
        self.registration_result = [[[[SOURCE_ID]]]]
        self.rename_result = [[[SOURCE_ID], "New title"]]
        self.finalize_status = "final"

    def __call__(self, request):
        assert request.method == "POST"
        rpc_id = request.url.params.get("rpcids")
        header = request.headers.get("x-goog-upload-command")
        stages = {"start": "upload_start", "upload, finalize": "upload_finalize"}
        rpc_stages = {"o4cbdc": "registration", "b7Wfje": "rename"}
        stage = stages.get(header, rpc_stages.get(rpc_id, "source_add"))
        self.requests.append((stage, request.read()))
        if rpc_id:
            self.rpc_ids.append(rpc_id)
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
        rpc_results = {"registration": self.registration_result, "rename": self.rename_result}
        result = rpc_results.get(stage, [[[[SOURCE_ID], "Example"]]])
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


@pytest.mark.parametrize(
    ("error_status", "reason_code"),
    [
        (None, "transport_error"),
        (403, "authentication_required"),
        (502, "http_error"),
        (307, "http_error"),
    ],
)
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
    reason_code,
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
    assert caught.value.reason_code == reason_code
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


def _source_row_registration(filename, repeated_id=SOURCE_ID, repeated_name=None):
    source = [[SOURCE_ID], filename, [None, None, [1, 2], None, 3], [None, 5]]
    repeated = [[repeated_id], repeated_name or filename, source[2], source[3]]
    return [[source], None, [[repeated]]]


@pytest.mark.parametrize(
    "result",
    [
        [None, [[SOURCE_ID]]],
        _source_row_registration("example.pdf"),
    ],
    ids=["legacy", "repeated-source-record"],
)
def test_guarded_registration_passes_the_verified_id_to_upload(tmp_path, guarded_client, result):
    client, transport = guarded_client
    transport.registration_result = result
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)
    checkpoint = []

    source = client.add_file(NOTEBOOK_ID, path, strict=True, on_registered=checkpoint.append)

    assert source == {"id": SOURCE_ID, "title": path.name}
    assert checkpoint == [SOURCE_ID]
    assert transport.stages == ["registration", "upload_start", "upload_finalize"]
    assert json.loads(transport.requests[1][1])["SOURCE_ID"] == SOURCE_ID
    assert transport.requests[2][1] == PDF_BYTES


@pytest.mark.parametrize(
    "result",
    [
        _source_row_registration("example.pdf", repeated_id=OTHER_SOURCE_ID),
        _source_row_registration("example.pdf", repeated_name="another.pdf"),
        _source_row_registration("another.pdf"),
    ],
    ids=["different-ids", "different-names", "wrong-name"],
)
def test_guarded_registration_rejects_unconfirmed_source_records(tmp_path, guarded_client, result):
    client, transport = guarded_client
    transport.registration_result = result
    path = tmp_path / "example.pdf"
    path.write_bytes(PDF_BYTES)
    checkpoint = []

    with pytest.raises(SourceMutationUnconfirmed, match="registration") as caught:
        client.add_file(NOTEBOOK_ID, path, strict=True, on_registered=checkpoint.append)

    assert caught.value.source_id is None
    assert checkpoint == []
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
    upload_root = tmp_path.resolve()
    path = upload_root / "example.pdf"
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
        allowed_file_roots=(upload_root,),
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


def test_guarded_upload_rejects_files_outside_allowed_directories(tmp_path, guarded_client):
    client, transport = guarded_client
    inside = tmp_path / "inside"
    inside.mkdir()
    path = tmp_path / "outside.pdf"
    path.write_bytes(PDF_BYTES)

    with pytest.raises(FileValidationError, match="allowed upload directory"):
        client.add_file(NOTEBOOK_ID, path, strict=True, allowed_file_roots=(inside,))

    assert transport.requests == []


@pytest.mark.parametrize("link_type", ["file", "directory"])
def test_guarded_upload_rejects_symbolic_links_before_reading(tmp_path, guarded_client, link_type):
    client, transport = guarded_client
    base = tmp_path.resolve()
    inside = base / "inside"
    outside = base / "outside"
    inside.mkdir()
    outside.mkdir()
    source = outside / "example.pdf"
    source.write_bytes(PDF_BYTES)
    try:
        if link_type == "file":
            path = inside / source.name
            path.symlink_to(source)
        else:
            link = inside / "link"
            link.symlink_to(outside, target_is_directory=True)
            path = link / source.name
    except (NotImplementedError, OSError):
        pytest.skip("This test requires symbolic links.")

    with pytest.raises(FileValidationError), open_source_file(path, (inside,)) as source_file:
        source_file.read()
    with pytest.raises(FileValidationError):
        client.add_file(NOTEBOOK_ID, path, strict=True, allowed_file_roots=(inside,))

    assert transport.requests == []


@pytest.mark.skipif(os.name == "nt", reason="This test checks relative POSIX file descriptors.")
def test_guarded_upload_rejects_a_replaced_directory(tmp_path, guarded_client, monkeypatch):
    client, transport = guarded_client
    inside = tmp_path.resolve() / "inside"
    selected = inside / "selected"
    selected.mkdir(parents=True)
    path = selected / "example.pdf"
    path.write_bytes(PDF_BYTES)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / path.name).write_bytes(b"Outside file.")
    original_open = os.open

    def replace_directory(name, flags, *args, **kwargs):
        if name == selected.name and kwargs.get("dir_fd") is not None:
            selected.rename(inside / "old")
            selected.symlink_to(outside, target_is_directory=True)
        return original_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_directory)

    with pytest.raises(FileValidationError):
        client.add_file(NOTEBOOK_ID, path, strict=True, allowed_file_roots=(inside,))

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

    with pytest.raises(SourceMutationUnconfirmed, match="source_add") as caught:
        getattr(client, method)(NOTEBOOK_ID, *arguments, strict=True)

    assert transport.stages == ["source_add"]
    assert caught.value.reason_code == (
        "authentication_required" if rpc_error == 16 else "rpc_error"
    )


@pytest.mark.parametrize(("version", "rpc_id"), [("v1", "izAoDd"), ("v2", "ozz5Z")])
@pytest.mark.parametrize("rpc_error", [None, 3])
def test_guarded_url_uses_the_configured_rpc_once(guarded_client, version, rpc_id, rpc_error):
    client, transport = guarded_client
    client._source_rpc_version = "v2" if version == "v1" else "v1"
    transport.rpc_error = rpc_error
    args = (NOTEBOOK_ID, "https://example.test/info")
    options = {"strict": True, "url_rpc_version": version}

    if rpc_error:
        with pytest.raises(SourceMutationUnconfirmed, match="source_add"):
            client.add_url_source(*args, **options)
    else:
        assert client.add_url_source(*args, **options) == {"id": SOURCE_ID, "title": "Example"}

    assert transport.rpc_ids == [rpc_id]


@pytest.mark.parametrize("rename_result", [[], [[None, "New title"]], [[[SOURCE_ID], "Old title"]]])
def test_guarded_rename_needs_a_matching_id_and_title(guarded_client, rename_result):
    client, transport = guarded_client
    transport.rename_result = rename_result

    with pytest.raises(SourceMutationUnconfirmed, match="rename") as caught:
        client.rename_source(NOTEBOOK_ID, SOURCE_ID, "New title", strict=True)

    assert caught.value.source_id == SOURCE_ID
    assert transport.stages == ["rename"]


def test_guarded_rename_confirms_a_matching_response(guarded_client):
    client, transport = guarded_client

    assert client.rename_source(NOTEBOOK_ID, SOURCE_ID, "New title", strict=True) == {
        "id": SOURCE_ID,
        "title": "New title",
    }
    assert transport.stages == ["rename"]


def test_guarded_wait_requires_an_explicit_ready_status(guarded_client, monkeypatch):
    client, _ = guarded_client
    pending = [[SOURCE_ID], "Example", []]
    ready = [*pending, [None, 2]]
    results = iter([["Notebook", [pending], NOTEBOOK_ID], ["Notebook", [ready], NOTEBOOK_ID]])

    monkeypatch.setattr(client, "get_notebook", lambda _: next(results), raising=False)

    result = client.wait_for_source_ready(
        NOTEBOOK_ID, SOURCE_ID, poll_interval=0, verify_inventory=True
    )

    assert result["status"] == 2
    assert list(results) == []


def test_guarded_wait_rejects_a_different_notebook(guarded_client, monkeypatch):
    client, _ = guarded_client
    result = ["Notebook", [[[SOURCE_ID], "Example", [], [None, 2]]], "different-notebook"]
    monkeypatch.setattr(client, "get_notebook", lambda _: result, raising=False)

    with pytest.raises(RPCError, match="different notebook"):
        client.wait_for_source_ready(NOTEBOOK_ID, SOURCE_ID, verify_inventory=True)
