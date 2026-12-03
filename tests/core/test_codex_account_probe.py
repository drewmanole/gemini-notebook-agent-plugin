"""Test the result and time limits of the Codex account check."""

import httpx
import pytest

from notebooklm_tools.core import codex_auth

EMAIL = "automation@example.com"
SESSION = {"name": "SID", "domain": ".google.com", "value": "test-cookie", "path": "/"}
BOOTSTRAP = (
    '<script>var WIZ_global_data = {"oPEP7c":"automation@example.com",'
    '"SNlM0e":"test-csrf","FdrFJe":"test-session","cfb2h":"test-build"};</script>'
)


@pytest.fixture
def use_probe_transport(monkeypatch):
    client = httpx.Client

    def apply(respond):
        monkeypatch.setattr(
            codex_auth.httpx,
            "Client",
            lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
        )

    return apply


@pytest.mark.parametrize(
    ("changed", "preferred_host", "expected"),
    [
        ({}, None, True),
        ({"name": "__Secure-1PSID"}, None, True),
        ({"name": "__Secure-3PSID"}, None, True),
        ({"name": "HSID"}, None, False),
        ({"domain": ".example.com"}, None, False),
        ({"domain": "google.com"}, None, False),
        ({"domain": "notebook.google.com"}, None, True),
        ({"domain": "notebook.google.com"}, "notebooklm.google.com", False),
        ({"expires": 1}, None, False),
        ({"path": "/login"}, None, False),
        ({"value": ""}, None, False),
    ],
)
def test_session_candidate_applies_at_the_notebook_root(changed, preferred_host, expected):
    cookie = {**SESSION, **changed}
    assert codex_auth.has_session_candidate([cookie], preferred_host) is expected


@pytest.mark.parametrize(
    ("status", "redirect", "body", "expected"),
    [
        (401, None, "", codex_auth.SignInRequired),
        (302, "https://accounts.google.com/", "", codex_auth.SignInRequired),
        (302, "/login", "", codex_auth.SignInRequired),
        (302, "https://notebook.google.com/login/", "", codex_auth.SignInRequired),
        (200, None, "landing-header-signin", codex_auth.SignInRequired),
        (503, None, "", codex_auth.AccountCheckUnavailable),
        (429, None, "", codex_auth.SetupError),
        (302, "http://accounts.google.com/", "", codex_auth.SetupError),
        (302, "https://notebook.google.com/unexpected", "", codex_auth.SetupError),
        (200, None, BOOTSTRAP.replace(EMAIL, "other@example.com"), codex_auth.SetupError),
        (200, None, "unknown page", codex_auth.SetupError),
    ],
)
def test_account_check_error_types(use_probe_transport, status, redirect, body, expected):
    requests = []

    def respond(request):
        requests.append(request.url.host)
        headers = {"Location": redirect} if redirect else {}
        return httpx.Response(status, headers=headers, text=body)

    use_probe_transport(respond)
    with pytest.raises(expected) as error:
        codex_auth.check_google_account([SESSION], EMAIL)
    assert type(error.value) is expected
    assert requests == ["notebooklm.google.com"]


def test_account_check_connection_error_is_safe(use_probe_transport):
    def respond(request):
        raise httpx.ConnectError("Test transport detail", request=request)

    use_probe_transport(respond)
    with pytest.raises(codex_auth.AccountCheckUnavailable, match="Check your connection") as error:
        codex_auth.check_google_account([SESSION], EMAIL)
    assert "Test transport detail" not in str(error.value)


def test_account_check_applies_remaining_time_to_each_redirect(monkeypatch, use_probe_transport):
    now = 10.0
    timeouts = []
    monkeypatch.setattr(codex_auth, "monotonic", lambda: now)

    def respond(request):
        nonlocal now
        timeouts.append(request.extensions["timeout"]["read"])
        if len(timeouts) == 1:
            now += 2
            return httpx.Response(302, headers={"Location": "https://notebook.google.com/"})
        return httpx.Response(200, text=BOOTSTRAP)

    use_probe_transport(respond)
    account = codex_auth.check_google_account([SESSION], EMAIL, deadline=13)
    assert account.base_host == "notebook.google.com"
    assert timeouts == [3, 1]


def test_account_check_stops_before_an_expired_request(monkeypatch, use_probe_transport):
    monkeypatch.setattr(codex_auth, "monotonic", lambda: 10)

    def respond(_request):
        pytest.fail("The time for the request expired")

    use_probe_transport(respond)
    with pytest.raises(codex_auth.AccountCheckTimedOut):
        codex_auth.check_google_account([SESSION], EMAIL, deadline=10)


def test_account_check_stops_when_the_deadline_expires_during_the_body(
    monkeypatch, use_probe_transport
):
    now = 10
    monkeypatch.setattr(codex_auth, "monotonic", lambda: now)

    class SlowBody(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal now
            yield b"<html>"
            now = 11
            yield BOOTSTRAP.encode()

    use_probe_transport(lambda _request: httpx.Response(200, stream=SlowBody()))
    with pytest.raises(codex_auth.AccountCheckTimedOut):
        codex_auth.check_google_account([SESSION], EMAIL, deadline=11)
