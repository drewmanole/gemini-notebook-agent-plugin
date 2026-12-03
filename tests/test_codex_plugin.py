"""Test the Codex plugin launch and authentication boundaries."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from notebooklm_tools import plugin
from notebooklm_tools.core.auth import AuthManager, load_cached_tokens
from notebooklm_tools.core.exceptions import AuthenticationError
from notebooklm_tools.mcp.tools.auth import refresh_auth, save_auth_tokens
from notebooklm_tools.mcp.tools.profiles import profile
from notebooklm_tools.utils.config import CODEX_PLUGIN_PROFILE_ENV, get_profile_dir, get_storage_dir

BOOTSTRAP = (
    '<script>var WIZ_global_data = {"oPEP7c":"automation@example.com",'
    '"SNlM0e":"test-csrf","FdrFJe":"test-session","cfb2h":"test-build"};</script>'
)
COOKIES = [
    {"name": "SID", "value": "test-cookie", "domain": ".google.com", "path": "/", "expires": -1}
]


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
        plugin._bootstrap(page, "automation@example.com")


def test_account_proof_checks_scope_before_following_a_redirect(monkeypatch):
    requested = []

    def respond(request):
        requested.append(str(request.url))
        if len(requested) == 1:
            return httpx.Response(302, headers={"Location": "https://notebook.google.com/"})
        return httpx.Response(302, headers={"Location": "https://accounts.google.com/"})

    client = httpx.Client
    monkeypatch.setattr(
        plugin.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(plugin.SetupError, match="did not accept"):
        plugin._check_google_account(COOKIES, "automation@example.com")
    assert requested == [
        "https://notebooklm.google.com/?authuser=0",
        "https://notebook.google.com/",
    ]


def test_login_checks_identity_before_protected_save_and_removes_firefox(plugin_state, monkeypatch):
    calls = []

    def extract(**kwargs):
        assert kwargs["wait_for_close"]
        browser_dir = kwargs["profile_dir"]
        assert browser_dir.parent == plugin_state
        (browser_dir / "cookies.sqlite").write_text("test browser state")
        calls.append(browser_dir)
        return {"cookies": COOKIES}

    def bind(cookies, email):
        assert cookies == COOKIES
        assert email == "automation@example.com"
        assert not calls[0].exists()
        return "test-csrf", "test-session", "test-build", "notebook.google.com"

    def save(**kwargs):
        assert kwargs["require_protected"]
        assert kwargs["email"] == "automation@example.com"
        assert kwargs["cookies"] == COOKIES
        assert kwargs["base_host"] == "notebook.google.com"
        assert plugin.get_storage_status("automation")["mode"] == "protected"

    monkeypatch.setattr(plugin, "extract_cookies_via_firefox", extract)
    monkeypatch.setattr(plugin, "_check_google_account", bind)
    monkeypatch.setattr(plugin, "AuthManager", lambda name: SimpleNamespace(save_profile=save))
    monkeypatch.setattr(plugin, "keystore_available", lambda: True)
    plugin._login("Automation@example.com")
    assert len(calls) == 1


def test_serve_checks_profile_and_isolates_auth_before_start(monkeypatch, plugin_state):
    from notebooklm_tools.mcp import server

    def check(cookies, email, host):
        assert cookies == COOKIES
        assert email == "automation@example.com"
        assert host == "notebook.google.com"
        assert CODEX_PLUGIN_PROFILE_ENV not in os.environ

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

    protected = SimpleNamespace(
        cookies=COOKIES,
        email="automation@example.com",
        base_host="notebook.google.com",
        browser_backend=plugin.BROWSER_BACKEND,
    )
    monkeypatch.setattr(plugin, "_protected_status", lambda: True)
    monkeypatch.setattr(plugin, "_check_google_account", check)
    monkeypatch.setattr(
        plugin,
        "AuthManager",
        lambda name: SimpleNamespace(load_profile=lambda **kwargs: protected),
    )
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
from types import SimpleNamespace
import sys
from notebooklm_tools import plugin

plugin._protected_status = lambda: True
plugin.AuthManager = lambda name: SimpleNamespace(
    load_profile=lambda **kwargs: SimpleNamespace(
        email="automation@example.com",
        base_host="notebook.google.com",
        browser_backend=plugin.BROWSER_BACKEND,
        cookies=[],
    )
)
plugin._check_google_account = lambda *args: None
sys.argv = ["notebooklm_tools.plugin", "serve"]
raise SystemExit(plugin.main())
"""
    command = StdioServerParameters(command=sys.executable, args=["-I", "-c", mock_google])
    async with stdio_client(command) as (read, write), ClientSession(read, write) as session:
        info = await session.initialize()
        assert "Automation account" in info.instructions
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
        assert "uses only its Automation profile" in response.content[0].text
