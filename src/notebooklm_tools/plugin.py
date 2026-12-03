"""Local setup and MCP launcher for the Codex plugin."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from notebooklm_tools.core.codex_auth import (
    BROWSER_BACKEND,
    PROFILE,
    SetupError,
    account_email,
    check_google_account,
    load_verified_account,
)
from notebooklm_tools.core.exceptions import AuthenticationError
from notebooklm_tools.services.auth import AuthManager
from notebooklm_tools.services.auth_storage import (
    get_storage_status,
    keystore_available,
    mark_new_profile_protected,
)
from notebooklm_tools.utils.config import (
    CODEX_PLUGIN_PROFILE_ENV,
    get_storage_dir,
    set_session_profile,
)
from notebooklm_tools.utils.firefox import extract_cookies_via_firefox

LOGIN_COMMAND = (
    "uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login"
)


def _configure_environment() -> None:
    directory = Path.home() / ".notebooklm-codex"
    if directory.is_symlink():
        raise SetupError("Use a regular directory for the Codex plugin state.")
    directory = directory.resolve()
    for variable in (
        "NOTEBOOKLM_COOKIES",
        "NLM_AUTH_STORAGE",
        "ALLOW_REAL_KEYSTORE",
        "NOTEBOOKLM_KEYSTORE_SERVICE_NAME",
        "NOTEBOOKLM_BASE_URL",
        "NOTEBOOKLM_PROJECT_ID",
        "NOTEBOOKLM_LOCATION",
        "NOTEBOOKLM_MCP_DEBUG",
        "NOTEBOOKLM_DEBUG",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(variable, None)
    os.environ["NOTEBOOKLM_MCP_CLI_PATH"] = str(directory)
    os.environ["NLM_PROFILE"] = PROFILE
    os.environ["NOTEBOOKLM_DISABLE_HEADLESS_REFRESH"] = "1"
    os.environ.pop(CODEX_PLUGIN_PROFILE_ENV, None)
    set_session_profile(None)
    from notebooklm_tools.utils.plugin_settings import validate_plugin_settings

    try:
        validate_plugin_settings()
    except ValueError as exc:
        raise SetupError(str(exc)) from None


def _protected_status(*, setup: bool = False) -> bool:
    if (get_storage_dir() / "auth.json").exists():
        raise SetupError("Remove the legacy credential file from the Codex plugin state directory.")
    status = get_storage_status(PROFILE)
    if (
        status["has_legacy"]
        or status["has_conflict"]
        or status["has_pending_op"]
        or ((status["has_marker"] or status["has_ciphertext"]) and status["mode"] != "protected")
    ):
        raise SetupError("The Automation profile has an incompatible credential store.")
    complete = status["mode"] == "protected" and status["has_marker"] and status["has_ciphertext"]
    if not complete and not setup:
        raise SetupError(
            f"Set up the protected Automation profile with {LOGIN_COMMAND} --account EMAIL."
        )
    return complete


def _login(expected_email: str, firefox_executable: Path | None = None) -> None:
    expected_email = account_email(expected_email)
    complete = _protected_status(setup=True)
    manager = AuthManager(PROFILE)
    revision = None
    if complete:
        current = manager.load_profile(require_protected=True)
        if account_email(current.email) != expected_email:
            raise SetupError("The protected profile is configured for a different Google account.")
        revision = current.revision
    if not keystore_available():
        raise SetupError("Unlock the operating system credential store and try again.")

    print(
        "Sign in to the Automation account in the separate Firefox window. Quit that Firefox when Notebook opens."
    )
    with TemporaryDirectory(prefix="notebooklm-firefox-", dir=get_storage_dir()) as temp:
        options = {"firefox_executable": firefox_executable} if firefox_executable else {}
        try:
            data = extract_cookies_via_firefox(
                profile_dir=Path(temp), wait_for_close=True, **options
            )
        except AuthenticationError as exc:
            raise SetupError(exc.message) from None
    verified = check_google_account(data["cookies"], expected_email)
    if not complete:
        mark_new_profile_protected(PROFILE)
    manager.save_profile(
        cookies=verified.cookies,
        csrf_token=verified.csrf_token,
        session_id=verified.session_id,
        email=expected_email,
        build_label=verified.build_label,
        base_host=verified.base_host,
        browser_backend=BROWSER_BACKEND,
        expected_revision=revision,
        require_protected=True,
    )
    print("The Automation account is saved in Protected Mode.")


def _serve() -> None:
    _protected_status()
    verified = load_verified_account(PROFILE)

    os.environ[CODEX_PLUGIN_PROFILE_ENV] = PROFILE
    from notebooklm_tools.mcp.server import mcp
    from notebooklm_tools.mcp.tools._utils import bind_plugin_client

    bind_plugin_client(verified)

    mcp.instructions = (
        "Use the dedicated Automation account. Sign in from a local terminal with the plugin "
        "login command. Keep credentials out of chat. Use the plugin skills for imports, "
        "cited research, and Studio tasks. Set confirm=true only after the user approves "
        "the exact action."
    )
    mcp.run(transport="stdio", show_banner=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Notebook Automation for Codex")
    subcommands = parser.add_subparsers(dest="action", required=True)
    login = subcommands.add_parser("login", help="Set up the Automation account in Protected Mode")
    login.add_argument(
        "--account", required=True, help="Google email address for the Automation account"
    )
    login.add_argument("--firefox", type=Path, help="Path to a separate Firefox executable")
    subcommands.add_parser("serve", help="Start the local MCP server")
    args = parser.parse_args()

    try:
        _configure_environment()
        if args.action == "login":
            _login(args.account, args.firefox)
        else:
            _serve()
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"Gemini Notebook setup failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Protected authentication failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
