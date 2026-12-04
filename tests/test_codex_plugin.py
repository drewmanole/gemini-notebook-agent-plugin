"""Test the Codex plugin launch and authentication boundaries."""

import json
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from notebooklm_tools import plugin
from notebooklm_tools.core import codex_auth
from notebooklm_tools.core.auth import AuthManager, load_cached_tokens
from notebooklm_tools.core.exceptions import AuthenticationError
from notebooklm_tools.mcp.tools import _utils
from notebooklm_tools.mcp.tools.auth import refresh_auth, save_auth_tokens
from notebooklm_tools.mcp.tools.profiles import profile
from notebooklm_tools.utils.config import CODEX_PLUGIN_PROFILE_ENV, get_profile_dir, get_storage_dir
from notebooklm_tools.utils.firefox import _read_google_cookies

BOOTSTRAP = (
    '<script>var WIZ_global_data = {"oPEP7c":"automation@example.com",'
    '"SNlM0e":"test-csrf","FdrFJe":"test-session","cfb2h":"test-build"};</script>'
)
COOKIES = [
    {"name": "SID", "value": "test-cookie", "domain": ".google.com", "path": "/", "expires": -1}
]
ACCOUNT = codex_auth.VerifiedAccount(
    "automation@example.com",
    COOKIES,
    "test-csrf",
    "test-session",
    "test-build",
    "notebook.google.com",
    "test-revision",
)


@pytest.fixture
def plugin_state(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("NOTEBOOKLM_COOKIES", "old-cookie")
    monkeypatch.setenv("NOTEBOOKLM_BASE_URL", "https://notebooklm.cloud.google.com")
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "other"))
    monkeypatch.setenv("NOTEBOOKLM_DISABLE_HEADLESS_REFRESH", "0")
    monkeypatch.setenv("NLM_PROFILE", "personal")
    monkeypatch.setenv("NLM_AUTH_STORAGE", "file")
    monkeypatch.setenv(CODEX_PLUGIN_PROFILE_ENV, "personal")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    monkeypatch.setattr(_utils, "_plugin_email", None)
    monkeypatch.setattr(_utils, "_client", None)
    plugin._configure_environment()
    return tmp_path / ".notebooklm-codex"


@pytest.mark.parametrize(
    "page",
    [
        BOOTSTRAP.replace("automation@example.com", "another@example.com"),
        BOOTSTRAP.replace('"SNlM0e"', '"oPEP7c":"another@example.com","SNlM0e"'),
        "<template>" + BOOTSTRAP + "</template>",
        BOOTSTRAP + BOOTSTRAP,
    ],
)
def test_account_proof_refuses_unknown_or_ambiguous_identity(page):
    with pytest.raises(plugin.SetupError):
        codex_auth._bootstrap(page, ACCOUNT.email)


def test_account_proof_checks_scope_before_following_a_redirect(monkeypatch):
    requested = []

    def respond(request):
        requested.append(str(request.url))
        if len(requested) == 1:
            return httpx.Response(302, headers={"Location": "https://notebook.google.com/"})
        return httpx.Response(302, headers={"Location": "https://accounts.google.com/"})

    client = httpx.Client
    monkeypatch.setattr(
        codex_auth.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(plugin.SetupError, match="expired"):
        codex_auth.check_google_account(COOKIES, ACCOUNT.email)
    assert requested == [
        "https://notebooklm.google.com/?authuser=0",
        "https://notebook.google.com/",
    ]


def test_account_proof_uses_the_strict_cookie_scope(monkeypatch):
    sent = []

    def respond(request):
        sent.append(request.headers.get("cookie", ""))
        if request.url.host == "notebooklm.google.com":
            return httpx.Response(302, headers={"Location": "https://notebook.google.com/"})
        return httpx.Response(200, text=BOOTSTRAP)

    client = httpx.Client
    monkeypatch.setattr(
        codex_auth.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    rows = [
        *COOKIES,
        {"name": "parent", "value": "test", "domain": "google.com"},
        {"name": "initial", "value": "test", "domain": "notebooklm.google.com"},
        {"name": "alternate", "value": "test", "domain": "notebook.google.com"},
        {"name": "expired", "value": "test", "domain": ".google.com", "expires": 1},
        {"name": "wrongpath", "value": "test", "domain": ".google.com", "path": "/path"},
    ]

    verified = codex_auth.check_google_account(rows, ACCOUNT.email)

    assert [set(header.split("; ")) for header in sent] == [
        {"SID=test-cookie", "initial=test"},
        {"SID=test-cookie", "alternate=test"},
    ]
    assert verified.base_host == "notebook.google.com"


@pytest.mark.parametrize("version, multiplier", [(15, 1), (16, 1000), (17, 1000)])
def test_firefox_uses_seconds_for_saved_expiry(tmp_path, version, multiplier):
    with closing(sqlite3.connect(tmp_path / "cookies.sqlite")) as db:
        db.execute(f"PRAGMA user_version = {version}")
        db.execute(
            "CREATE TABLE moz_cookies (name, value, host, path, expiry, isSecure, isHttpOnly)"
        )
        db.execute(
            "INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("SID", "test-cookie", ".google.com", "/", 1_950_000_000 * multiplier, 1, 1),
        )
        db.commit()

    assert _read_google_cookies(tmp_path)[0]["expires"] == 1_950_000_000


@pytest.mark.parametrize(
    "status, error", [(401, "Sign in"), (429, "Try again"), (503, "HTTP 503"), (None, "connection")]
)
def test_account_check_reports_provider_and_network_errors(monkeypatch, status, error):
    def respond(request):
        if status is None:
            raise httpx.ConnectError("Internal detail", request=request)
        return httpx.Response(status, text="Internal detail")

    client = httpx.Client
    monkeypatch.setattr(
        codex_auth.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(plugin.SetupError, match=error) as failure:
        codex_auth.check_google_account(COOKIES, ACCOUNT.email)
    assert "Internal detail" not in str(failure.value)


def test_verified_session_rotation_round_trips_through_protected_storage(
    monkeypatch, plugin_state, fake_credential_store
):
    requests = []

    def respond(request):
        requests.append(request.headers.get("cookie", ""))
        return httpx.Response(
            200,
            headers={"set-cookie": "SID=rotated-test; Domain=google.com; Path=/"},
            text=BOOTSTRAP,
        )

    client = httpx.Client
    monkeypatch.setattr(
        codex_auth.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    plugin.mark_new_profile_protected(plugin.PROFILE)
    manager = AuthManager(plugin.PROFILE)
    first = manager.save_profile(
        COOKIES,
        email=ACCOUNT.email,
        base_host="notebooklm.google.com",
        browser_backend=plugin.BROWSER_BACKEND,
        require_protected=True,
    )

    checked = codex_auth.load_verified_account(plugin.PROFILE)
    saved = manager.load_profile(require_protected=True)
    assert checked.revision == saved.revision != first.revision
    assert saved.cookies[0]["value"] == "rotated-test"
    assert "expires" not in saved.cookies[0]
    assert codex_auth.load_verified_account(plugin.PROFILE).revision == checked.revision
    assert requests == ["SID=test-cookie", "SID=rotated-test"]
    assert not (plugin_state / "profiles" / plugin.PROFILE / "cookies.json").exists()

    monkeypatch.setenv(CODEX_PLUGIN_PROFILE_ENV, plugin.PROFILE)
    _utils.bind_plugin_client(checked)
    client_before = _utils.get_client()
    assert requests == ["SID=test-cookie", "SID=rotated-test"]
    assert refresh_auth()["status"] == "success"
    assert _utils.get_client() is not client_before
    assert requests[-1] == "SID=rotated-test"


def test_verification_keeps_credentials_saved_during_the_check(
    monkeypatch, plugin_state, fake_credential_store
):
    plugin.mark_new_profile_protected(plugin.PROFILE)
    manager = AuthManager(plugin.PROFILE)
    manager.save_profile(
        COOKIES,
        email=ACCOUNT.email,
        base_host=ACCOUNT.base_host,
        browser_backend=plugin.BROWSER_BACKEND,
        require_protected=True,
    )

    def respond(request):
        manager.save_profile(COOKIES, csrf_token="newer-login", require_protected=True)
        return httpx.Response(200, text=BOOTSTRAP)

    client = httpx.Client
    monkeypatch.setattr(
        codex_auth.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(plugin.SetupError, match="changed during the account check"):
        codex_auth.load_verified_account(plugin.PROFILE)
    assert manager.load_profile(require_protected=True).csrf_token == "newer-login"


def test_replacement_revision_requires_an_account_check(
    monkeypatch, plugin_state, fake_credential_store
):
    plugin.mark_new_profile_protected(plugin.PROFILE)
    manager = AuthManager(plugin.PROFILE)
    first = manager.save_profile(COOKIES, email=ACCOUNT.email, require_protected=True)
    monkeypatch.setenv(CODEX_PLUGIN_PROFILE_ENV, plugin.PROFILE)
    _utils.bind_plugin_client(replace(ACCOUNT, revision=first.revision))
    assert _utils.get_client()._auth_revision == first.revision
    second = manager.save_profile(COOKIES, csrf_token="different", require_protected=True)
    assert second.revision != first.revision

    def refuse(profile_name, *, expected_email):
        assert profile_name == plugin.PROFILE
        assert expected_email == ACCOUNT.email
        raise plugin.SetupError("The protected profile uses a different Google account.")

    monkeypatch.setattr(_utils, "load_verified_account", refuse)
    with pytest.raises(plugin.SetupError, match="different Google account"):
        _utils.get_client()
    assert _utils._client is None
    assert refresh_auth()["status"] == "error"


@pytest.mark.parametrize("matching_account", [True, False], ids=["selected", "different"])
def test_login_checks_identity_before_protected_save_and_removes_firefox(
    plugin_state, monkeypatch, matching_account
):
    calls = []
    saved = []
    selected_email = "Analyst+Notebook@research.example.org"
    expected_email = selected_email.casefold()
    provider_email = selected_email if matching_account else "other@research.example.org"
    firefox_executable = plugin_state / "firefox"
    process = SimpleNamespace(poll=lambda: None)
    closed = False

    @contextmanager
    def launch(browser_dir, executable):
        nonlocal closed
        assert executable == firefox_executable
        assert browser_dir.parent == plugin_state
        calls.append(browser_dir)
        try:
            yield process
        finally:
            closed = True

    def bind(cookies, email, host, *, deadline):
        assert cookies == COOKIES
        assert email == expected_email
        assert host == "notebooklm.google.com"
        assert deadline > plugin.time.monotonic()
        assert calls[0].exists()
        assert not closed
        page = BOOTSTRAP.replace(ACCOUNT.email, provider_email)
        csrf, session, build = codex_auth._bootstrap(page, email)
        return replace(ACCOUNT, email=email, csrf_token=csrf, session_id=session, build_label=build)

    def save(**kwargs):
        assert closed
        assert not calls[0].exists()
        assert kwargs["require_protected"]
        assert kwargs["email"] == expected_email
        assert kwargs["cookies"] == COOKIES
        assert kwargs["base_host"] == "notebook.google.com"
        assert plugin.get_storage_status("automation")["mode"] == "protected"
        saved.append(kwargs)

    monkeypatch.setattr(plugin, "open_firefox_profile", launch)
    monkeypatch.setattr(plugin, "read_google_cookies", lambda *args, **kwargs: COOKIES)
    monkeypatch.setattr(plugin, "check_google_account", bind)
    monkeypatch.setattr(plugin, "AuthManager", lambda name: SimpleNamespace(save_profile=save))
    monkeypatch.setattr(plugin, "keystore_available", lambda: True)
    if matching_account:
        plugin._login(selected_email, firefox_executable)
        assert len(saved) == 1
    else:
        with pytest.raises(plugin.SetupError, match="Google returned a different account."):
            plugin._login(selected_email, firefox_executable)
        assert not saved
        assert not plugin.get_storage_status(plugin.PROFILE)["has_marker"]
    assert len(calls) == 1
    assert closed and not calls[0].exists()


@pytest.fixture
def login_clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(plugin, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


def test_login_checks_only_changed_cookies_and_limits_requests(monkeypatch, login_clock, tmp_path):
    requests = []

    def snapshot(*args, **kwargs):
        if login_clock.now < 2:
            return []
        if login_clock.now < 3:
            return COOKIES
        return [{**COOKIES[0], "value": "new-test-cookie"}]

    def check(rows, email, host, *, deadline):
        requests.append((login_clock.now, email, deadline))
        if rows == COOKIES:
            raise codex_auth.SignInRequired("Sign in to the selected account.")
        return ACCOUNT

    monkeypatch.setattr(plugin, "read_google_cookies", snapshot)
    monkeypatch.setattr(plugin, "check_google_account", check)
    process = SimpleNamespace(poll=lambda: None)
    assert (
        plugin._wait_for_verified_session(process, tmp_path, ACCOUNT.email, deadline=20) == ACCOUNT
    )
    assert requests == [(2.0, ACCOUNT.email, 20), (7.0, ACCOUNT.email, 20)]


def test_login_retries_one_unavailable_account_check(monkeypatch, login_clock, tmp_path):
    requests = []

    def unavailable(*args, **kwargs):
        requests.append(login_clock.now)
        raise codex_auth.AccountCheckUnavailable("Could not reach Google.")

    monkeypatch.setattr(plugin, "read_google_cookies", lambda *args, **kwargs: COOKIES)
    monkeypatch.setattr(plugin, "check_google_account", unavailable)
    process = SimpleNamespace(poll=lambda: None)
    with pytest.raises(codex_auth.AccountCheckUnavailable):
        plugin._wait_for_verified_session(process, tmp_path, ACCOUNT.email, deadline=30)
    assert requests == [0, 10]


def test_login_accepts_a_new_snapshot_after_a_normal_exit(monkeypatch, login_clock, tmp_path):
    requests = []

    def snapshot(*args, **kwargs):
        if login_clock.now == 0:
            return COOKIES
        return [{**COOKIES[0], "value": "final-test-cookie"}]

    def check(rows, email, host, *, deadline):
        requests.append(login_clock.now)
        if rows == COOKIES:
            raise codex_auth.SignInRequired("Sign in to the selected account.")
        return ACCOUNT

    monkeypatch.setattr(plugin, "read_google_cookies", snapshot)
    monkeypatch.setattr(plugin, "check_google_account", check)
    process = SimpleNamespace(poll=lambda: 0 if login_clock.now >= 1 else None)
    assert (
        plugin._wait_for_verified_session(process, tmp_path, ACCOUNT.email, deadline=20) == ACCOUNT
    )
    assert requests == [0, 5]


def test_login_checks_the_host_that_can_receive_a_host_only_cookie(
    monkeypatch, login_clock, tmp_path
):
    rows = [{**COOKIES[0], "domain": "notebook.google.com"}]

    def check(candidate, email, host, *, deadline):
        assert candidate == rows
        assert host == "notebook.google.com"
        return ACCOUNT

    monkeypatch.setattr(plugin, "read_google_cookies", lambda *args, **kwargs: rows)
    monkeypatch.setattr(plugin, "check_google_account", check)
    process = SimpleNamespace(poll=lambda: None)
    assert (
        plugin._wait_for_verified_session(process, tmp_path, ACCOUNT.email, deadline=20) == ACCOUNT
    )


def test_login_checks_the_other_notebook_address_after_a_sign_in_redirect(
    monkeypatch, login_clock, tmp_path
):
    requests = []

    def snapshot(path, *, deadline, allow_locked_snapshot):
        assert allow_locked_snapshot
        return COOKIES

    def check(rows, email, host, *, deadline):
        requests.append((host, login_clock.now))
        if host == "notebooklm.google.com":
            raise codex_auth.SignInRequired("Google requested sign-in.")
        return ACCOUNT

    monkeypatch.setattr(plugin, "read_google_cookies", snapshot)
    monkeypatch.setattr(plugin, "check_google_account", check)
    process = SimpleNamespace(poll=lambda: None)
    assert (
        plugin._wait_for_verified_session(process, tmp_path, ACCOUNT.email, deadline=20) == ACCOUNT
    )
    assert requests == [("notebooklm.google.com", 0), ("notebook.google.com", 5)]


@pytest.mark.parametrize(
    ("exit_code", "message"),
    [(None, "timed out before a session"), (0, "Firefox closed before"), (-9, "exit code -9")],
)
def test_login_reports_exit_or_timeout_without_a_session(
    monkeypatch, login_clock, tmp_path, exit_code, message
):
    def unexpected_check(*args, **kwargs):
        pytest.fail("The launcher sent a request without a session candidate.")

    monkeypatch.setattr(plugin, "read_google_cookies", lambda *args, **kwargs: [])
    monkeypatch.setattr(plugin, "check_google_account", unexpected_check)
    with pytest.raises(codex_auth.SetupError, match=message):
        plugin._wait_for_verified_session(
            SimpleNamespace(poll=lambda: exit_code), tmp_path, ACCOUNT.email, deadline=3
        )


@pytest.mark.parametrize(
    "error",
    [
        codex_auth.SetupError("Google returned a different account."),
        codex_auth.SetupError("Google limited the account check."),
    ],
)
def test_login_stops_and_skips_storage_on_a_terminal_check_error(plugin_state, monkeypatch, error):
    paths = []

    @contextmanager
    def launch(path, executable):
        paths.append(path)
        yield SimpleNamespace(poll=lambda: None)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(plugin, "open_firefox_profile", launch)
    monkeypatch.setattr(plugin, "read_google_cookies", lambda *args, **kwargs: COOKIES)
    monkeypatch.setattr(plugin, "check_google_account", fail)
    monkeypatch.setattr(plugin, "keystore_available", lambda: True)
    with pytest.raises(codex_auth.SetupError, match=error.message):
        plugin._login(ACCOUNT.email)
    assert paths and not paths[0].exists()
    assert not plugin.get_storage_status(plugin.PROFILE)["has_marker"]


def test_first_login_save_failure_removes_only_the_unsaved_marker(plugin_state, monkeypatch):
    def fail(**kwargs):
        raise OSError("Cannot save the test profile.")

    manager = SimpleNamespace(save_profile=fail)
    with pytest.raises(codex_auth.SetupError, match="Could not save"):
        plugin._save_verified_session(manager, ACCOUNT, replacing=False, revision=None)
    assert not plugin.get_storage_status(plugin.PROFILE)["has_marker"]


def test_cancelled_login_removes_the_browser_profile_and_preserves_the_session(
    plugin_state, monkeypatch, fake_credential_store
):
    manager = AuthManager(plugin.PROFILE)
    plugin.mark_new_profile_protected(plugin.PROFILE)
    existing = manager.save_profile(
        COOKIES, email=ACCOUNT.email, base_host=ACCOUNT.base_host, require_protected=True
    )
    closed = []

    @contextmanager
    def launch(path, executable):
        try:
            yield SimpleNamespace(poll=lambda: None)
        finally:
            closed.append(path)

    def cancel(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(plugin, "open_firefox_profile", launch)
    monkeypatch.setattr(plugin, "read_google_cookies", cancel)
    monkeypatch.setattr(plugin, "keystore_available", lambda: True)
    with pytest.raises(KeyboardInterrupt):
        plugin._login(ACCOUNT.email)
    assert closed and not closed[0].exists()
    assert manager.load_profile(require_protected=True).revision == existing.revision


def test_first_login_does_not_replace_a_concurrent_profile(plugin_state, fake_credential_store):
    manager = AuthManager(plugin.PROFILE)
    plugin.mark_new_profile_protected(plugin.PROFILE)
    existing = manager.save_profile(
        COOKIES, email=ACCOUNT.email, base_host=ACCOUNT.base_host, require_protected=True
    )
    with pytest.raises(codex_auth.SetupError, match="profile changed"):
        plugin._save_verified_session(manager, ACCOUNT, replacing=False, revision=None)
    assert manager.load_profile(require_protected=True).revision == existing.revision


def test_serve_checks_profile_and_isolates_auth_before_start(monkeypatch, plugin_state):
    from notebooklm_tools.mcp import server

    def check(profile_name):
        assert profile_name == plugin.PROFILE
        assert CODEX_PLUGIN_PROFILE_ENV not in os.environ
        return ACCOUNT

    def start(**kwargs):
        assert kwargs == {"transport": "stdio", "show_banner": False}
        assert os.environ[CODEX_PLUGIN_PROFILE_ENV] == "automation"
        assert os.environ["NLM_PROFILE"] == "automation"
        assert os.environ["NOTEBOOKLM_DISABLE_HEADLESS_REFRESH"] == "1"
        for key in ("NOTEBOOKLM_COOKIES", "NOTEBOOKLM_BASE_URL", "NLM_AUTH_STORAGE", "HTTPS_PROXY"):
            assert key not in os.environ
        assert get_storage_dir() == plugin_state
        assert save_auth_tokens("old-cookie")["status"] == "error"
        assert refresh_auth("personal")["status"] == "error"
        assert profile("switch", "personal")["status"] == "error"
        assert _utils._client._auth_revision == ACCOUNT.revision
        assert _utils._client._base_host == ACCOUNT.base_host
        assert _utils._client.csrf_token == ACCOUNT.csrf_token

    monkeypatch.setattr(plugin, "_protected_status", lambda: True)
    monkeypatch.setattr(plugin, "load_verified_account", check)
    monkeypatch.setattr(server.mcp, "run", start)
    monkeypatch.setattr(server.mcp, "instructions", server.mcp.instructions)
    plugin._serve()


def test_protected_mode_requires_disk_marker_and_rejects_plaintext(plugin_state):
    with pytest.raises(plugin.SetupError, match="Set up"):
        plugin._protected_status()

    plaintext = get_profile_dir("automation") / "cookies.json"
    plaintext.write_text(json.dumps({"SID": "old-cookie"}), encoding="utf-8")
    with pytest.raises(plugin.SetupError, match="incompatible"):
        plugin._protected_status(setup=True)
    with pytest.raises(AuthenticationError, match="Protected"):
        AuthManager("automation").load_profile(require_protected=True)
    with pytest.raises(AuthenticationError, match="Protected"):
        AuthManager("automation").save_profile(COOKIES, require_protected=True)

    plaintext.unlink()
    (plugin_state / "auth.json").write_text(json.dumps({"cookies": {"SID": "old-cookie"}}))
    os.environ[CODEX_PLUGIN_PROFILE_ENV] = "automation"
    assert load_cached_tokens() is None


def test_package_manifest_runs_isolated_and_uses_std_io():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "plugin.json").read_text())
    declaration = json.loads((root / "mcp.json").read_text())["mcpServers"][manifest["name"]]
    assert declaration["type"] == "stdio"
    assert declaration["cwd"] == "${PLUGIN_ROOT}"
    assert declaration["args"][-5:] == ["python", "-I", "-m", "notebooklm_tools.plugin", "serve"]


@pytest.mark.asyncio
async def test_protected_plugin_advertises_upstream_and_import_tools_on_stdio():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    mock_google = """
import sys
from notebooklm_tools import plugin
from notebooklm_tools.core.codex_auth import VerifiedAccount

plugin._protected_status = lambda: True
plugin.load_verified_account = lambda *args: VerifiedAccount(
    "automation@example.com", [], "test-csrf", "test-session", "test-build",
    "notebook.google.com", "test-revision"
)
sys.argv = ["notebooklm_tools.plugin", "serve"]
raise SystemExit(plugin.main())
"""
    command = StdioServerParameters(command=sys.executable, args=["-I", "-c", mock_google])
    async with stdio_client(command) as (read, write), ClientSession(read, write) as session:
        info = await session.initialize()
        assert "selected Google account" in info.instructions
        tools = await session.list_tools()
        names = {tool.name for tool in tools.tools}
        assert {
            "notebook_get",
            "source_add",
            "studio_create",
            "research_start",
            "library_compare",
            "library_import",
            "operations_get",
            "operations_list",
            "operations_reconcile",
        } <= names
        response = await session.call_tool("profile", {"action": "switch", "name": "personal"})
        assert "uses only its protected profile" in response.content[0].text
