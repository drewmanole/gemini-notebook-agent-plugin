"""Local setup and MCP launcher for the Codex plugin."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from notebooklm_tools.core.codex_auth import (
    BROWSER_BACKEND,
    COOKIE_DOMAINS,
    HOSTS,
    PROFILE,
    AccountCheckUnavailable,
    SetupError,
    SignInRequired,
    VerifiedAccount,
    account_email,
    check_google_account,
    has_session_candidate,
    load_verified_account,
)
from notebooklm_tools.core.credential_store import (
    CredentialStoreError,
    StaleRevisionError,
    get_profile_lock,
)
from notebooklm_tools.core.exceptions import AuthenticationError
from notebooklm_tools.services.auth import AuthManager
from notebooklm_tools.services.auth_storage import (
    discard_unsaved_profile,
    get_storage_status,
    keystore_available,
    mark_new_profile_protected,
)
from notebooklm_tools.utils.config import (
    CODEX_PLUGIN_PROFILE_ENV,
    get_storage_dir,
    set_session_profile,
)
from notebooklm_tools.utils.firefox import open_firefox_profile, read_google_cookies

LOGIN_COMMAND = (
    "uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login"
)
_LOGIN_TIMEOUT = 600
_PROBE_INTERVAL = 5
_NETWORK_RETRY_DELAY = 10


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


def _cookie_fingerprint(rows: list[dict]) -> bytes:
    """Identify the current Notebook cookie snapshot in memory."""
    serialized = sorted(
        json.dumps(row, sort_keys=True, separators=(",", ":"))
        for row in rows
        if row["domain"].removeprefix(".") in COOKIE_DOMAINS
    )
    return hashlib.sha256(json.dumps(serialized).encode()).digest()


def _wait_for_verified_session(
    process: subprocess.Popen[bytes],
    profile_dir: Path,
    expected_email: str,
    *,
    deadline: float,
) -> VerifiedAccount:
    """Check the session while Firefox has the temporary profile open."""
    last_checked: dict[str, bytes] = {}
    next_probe = time.monotonic()
    retry_host = None
    final_rows = None
    while (now := time.monotonic()) < deadline:
        exit_code = process.poll()
        if exit_code not in (None, 0):
            raise SetupError(f"Firefox stopped during sign-in (exit code {exit_code}).")
        rows = final_rows
        if rows is None:
            try:
                rows = read_google_cookies(
                    profile_dir, deadline=min(now + 2, deadline), allow_locked_snapshot=True
                )
            except TimeoutError:
                rows = []
            if exit_code == 0:
                final_rows = rows
        fingerprint = _cookie_fingerprint(rows)
        candidates = [host for host in HOSTS if has_session_candidate(rows, host)]
        host = (
            retry_host
            if retry_host in candidates
            else next((host for host in candidates if last_checked.get(host) != fingerprint), None)
        )
        now = time.monotonic()
        if host is not None and next_probe <= now < deadline:
            if not last_checked:
                print("Checking the Automation session with Google.", flush=True)
            last_checked[host] = fingerprint
            next_probe = now + _PROBE_INTERVAL
            is_retry = host == retry_host
            retry_host = None
            try:
                return check_google_account(rows, expected_email, host, deadline=deadline)
            except SignInRequired:
                # The same session can work at the other approved Notebook address.
                pass
            except AccountCheckUnavailable:
                if is_retry or exit_code == 0:
                    raise
                retry_host = host
                next_probe = time.monotonic() + _NETWORK_RETRY_DELAY
                print("The account check failed. Trying again in 10 seconds.", flush=True)
        if exit_code == 0 and host is None:
            raise SetupError("Firefox closed before Google confirmed the Automation account.")
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(1, remaining))
    if not last_checked:
        raise SetupError("Firefox sign-in timed out before a session was available.")
    raise SetupError(
        "Sign-in timed out while waiting for Google to confirm the Automation account."
    )


def _save_verified_session(
    manager: AuthManager, verified: VerifiedAccount, *, replacing: bool, revision: str | None
) -> None:
    """Save the verified session without replacing a concurrent sign-in."""
    try:
        with get_profile_lock(PROFILE):
            if _protected_status(setup=True) != replacing:
                raise SetupError("The Automation profile changed during sign-in. Run login again.")
            marked = not replacing and not get_storage_status(PROFILE)["has_marker"]
            try:
                if marked:
                    mark_new_profile_protected(PROFILE)
                manager.save_profile(
                    cookies=verified.cookies,
                    csrf_token=verified.csrf_token,
                    session_id=verified.session_id,
                    email=verified.email,
                    build_label=verified.build_label,
                    base_host=verified.base_host,
                    browser_backend=BROWSER_BACKEND,
                    expected_revision=revision,
                    require_protected=True,
                )
            except BaseException:
                if marked:
                    with suppress(OSError):
                        discard_unsaved_profile(PROFILE)
                raise
    except StaleRevisionError:
        raise SetupError(
            "The Automation profile changed during sign-in. Run login again."
        ) from None
    except (CredentialStoreError, OSError):
        raise SetupError("Could not save the protected Automation session.") from None


def _login(expected_email: str, firefox_executable: Path | None = None) -> None:
    expected_email = account_email(expected_email)
    manager = AuthManager(PROFILE)
    with get_profile_lock(PROFILE):
        complete = _protected_status(setup=True)
        revision = None
        if complete:
            current = manager.load_profile(require_protected=True)
            if account_email(current.email) != expected_email:
                raise SetupError(
                    "The protected profile is configured for a different Google account."
                )
            revision = current.revision
            if not revision:
                raise SetupError("Could not read the revision of the protected Automation profile.")
    if not keystore_available():
        raise SetupError("Unlock the operating system credential store and try again.")

    try:
        with TemporaryDirectory(prefix="notebooklm-firefox-", dir=get_storage_dir()) as temp:
            profile_dir = Path(temp)
            with open_firefox_profile(profile_dir, firefox_executable) as process:
                print(
                    "Sign in to Automation in the separate Firefox window. Keep Firefox open.",
                    flush=True,
                )
                verified = _wait_for_verified_session(
                    process, profile_dir, expected_email, deadline=time.monotonic() + _LOGIN_TIMEOUT
                )
                print("Google confirmed the Automation account. Saving the session.", flush=True)
    except SetupError:
        raise
    except AuthenticationError as exc:
        raise SetupError(exc.message) from None
    _save_verified_session(manager, verified, replacing=complete, revision=revision)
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
    except KeyboardInterrupt:
        print("Sign-in stopped.", file=sys.stderr)
        return 130
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"Gemini Notebook setup failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Protected authentication failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
