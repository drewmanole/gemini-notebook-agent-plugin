"""Local setup and MCP launcher for the Codex plugin."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from html.parser import HTMLParser
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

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

PROFILE = "automation"
BROWSER_BACKEND = "codex_firefox"
LOGIN_COMMAND = (
    "uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login"
)
HOSTS = ("notebooklm.google.com", "notebook.google.com")
COOKIE_DOMAINS = {"google.com", *HOSTS}
EMAIL = re.compile(r"[^\s@]+@[^\s@]+")
ASSIGNMENT = re.compile(
    r"\A\s*(?P<closure>\(\s*function\s*\(\s*\)\s*\{\s*)?"
    r"(?:var\s+|window\s*\.\s*)?WIZ_global_data\s*=\s*"
)
CLOSURE = re.compile(r"\s*;?\s*\}\s*\)\s*\(\s*\)\s*;?\s*")
INERT_TAGS = {
    "iframe",
    "math",
    "noembed",
    "noframes",
    "noscript",
    "plaintext",
    "style",
    "svg",
    "template",
    "textarea",
    "title",
    "xmp",
}


class SetupError(RuntimeError):
    """An error message that can be shown without session data."""


class _BootstrapScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inert: list[str] = []
        self.script: list[str] | None = None
        self.assignments: list[tuple[str, re.Match[str]]] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag in INERT_TAGS:
            self.inert.append(tag)
        if tag == "script" and not self.inert:
            fields = dict(attrs)
            script_type = (fields.get("type") or "").strip().lower()
            if (
                len(fields) == len(attrs)
                and "src" not in fields
                and script_type
                in {
                    "",
                    "text/javascript",
                    "application/javascript",
                }
            ):
                self.script = []

    def handle_data(self, data: str) -> None:
        if self.script is not None:
            self.script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.script is not None:
            raw = "".join(self.script)
            if match := ASSIGNMENT.match(raw):
                self.assignments.append((raw, match))
            self.script = None
        if self.inert and self.inert[-1] == tag and tag != "plaintext":
            self.inert.pop()


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def _bootstrap(page: str, expected_email: str) -> tuple[str, str, str]:
    scripts = _BootstrapScripts()
    try:
        scripts.feed(page)
        scripts.close()
        [(raw, match)] = scripts.assignments
        data, end = json.JSONDecoder(object_pairs_hook=_unique_fields).raw_decode(raw, match.end())
        tail = raw[end:]
        closed = CLOSURE.fullmatch(tail) if match["closure"] else tail.strip() in {"", ";"}
        if not closed or not isinstance(data, dict) or not isinstance(data.get("oPEP7c"), str):
            raise ValueError
        if data["oPEP7c"].casefold() != expected_email.casefold():
            raise SetupError(
                "Google returned a different account. Sign in to the Automation account."
            )
        values = [data.get(key) for key in ("SNlM0e", "FdrFJe", "cfb2h")]
        if not all(
            isinstance(value, str) and 0 < len(value) <= 4096 and value.isprintable()
            for value in values
        ):
            raise ValueError
        return tuple(values)
    except (ValueError, RecursionError):
        raise SetupError(
            "The Notebook page did not supply a verifiable account and session."
        ) from None


def _check_google_account(
    rows: list[dict],
    expected_email: str,
    preferred_host: str | None = None,
) -> tuple[str, str, str, str]:
    if not isinstance(rows, list) or not rows or len(rows) > 256:
        raise SetupError("The saved profile has no structured Google cookies.")

    jar = CookieJar(DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))
    for row in rows:
        domain = row["domain"]
        if domain.removeprefix(".") not in COOKIE_DOMAINS:
            continue
        is_domain = domain.startswith(".")
        expiry = row["expires"] or None
        jar.set_cookie(
            Cookie(
                version=0,
                name=row["name"],
                value=row["value"],
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=is_domain,
                domain_initial_dot=is_domain,
                path=row["path"],
                path_specified=True,
                secure=True,
                expires=expiry,
                discard=expiry is None,
                comment=None,
                comment_url=None,
                rest={},
            )
        )

    host = preferred_host if preferred_host in HOSTS else HOSTS[0]
    url = httpx.URL(f"https://{host}/?authuser=0")
    with httpx.Client(cookies=jar, trust_env=False, follow_redirects=False, timeout=15) as client:
        for _ in range(4):
            with client.stream("GET", url) as response:
                if response.is_redirect and response.headers.get("location"):
                    target = url.join(response.headers["location"])
                    if (
                        target.scheme != "https"
                        or target.host not in HOSTS
                        or target.port not in {None, 443}
                        or target.userinfo
                        or target.path != "/"
                        or target.fragment
                    ):
                        raise SetupError("Google did not accept this saved Notebook session.")
                    url = target
                    continue
                if response.status_code != 200:
                    raise SetupError(
                        f"Google returned HTTP {response.status_code} during the account check."
                    )

                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > 4 * 1024 * 1024:
                        raise SetupError(
                            "The Google response exceeds the account check size limit."
                        )
                return *_bootstrap(body.decode("utf-8"), expected_email), url.host
    raise SetupError("Google returned too many redirects during the account check.")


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


def _account(value: str | None) -> str:
    if value is None or len(value) > 254 or not EMAIL.fullmatch(value) or not value.isprintable():
        raise SetupError("Enter the Google email address for the Automation account.")
    return value.casefold()


def _login(expected_email: str) -> None:
    expected_email = _account(expected_email)
    complete = _protected_status(setup=True)
    manager = AuthManager(PROFILE)
    revision = None
    if complete:
        current = manager.load_profile(require_protected=True)
        if _account(current.email) != expected_email:
            raise SetupError("The protected profile is configured for a different Google account.")
        revision = current.revision
    if not keystore_available():
        raise SetupError("Unlock the operating system credential store and try again.")

    print(
        "Sign in to the Automation account in the separate Firefox window. Quit that Firefox when Notebook opens."
    )
    with TemporaryDirectory(prefix="notebooklm-firefox-", dir=get_storage_dir()) as temp:
        data = extract_cookies_via_firefox(profile_dir=Path(temp), wait_for_close=True)
    cookies = [row for row in data["cookies"] if row["domain"].removeprefix(".") in COOKIE_DOMAINS]
    csrf, session, build, host = _check_google_account(cookies, expected_email)
    if not complete:
        mark_new_profile_protected(PROFILE)
    manager.save_profile(
        cookies=cookies,
        csrf_token=csrf,
        session_id=session,
        email=expected_email,
        build_label=build,
        base_host=host,
        browser_backend=BROWSER_BACKEND,
        expected_revision=revision,
        require_protected=True,
    )
    print("The Automation account is saved in Protected Mode.")


def _serve() -> None:
    _protected_status()
    profile = AuthManager(PROFILE).load_profile(require_protected=True)
    expected_email = _account(profile.email)
    if profile.base_host not in HOSTS or profile.browser_backend != BROWSER_BACKEND:
        raise SetupError("Set up the Automation account with the plugin login command.")
    _check_google_account(profile.cookies, expected_email, profile.base_host)

    os.environ[CODEX_PLUGIN_PROFILE_ENV] = PROFILE
    from notebooklm_tools.mcp.server import mcp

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
    subcommands.add_parser("serve", help="Start the local MCP server")
    args = parser.parse_args()

    try:
        _configure_environment()
        if args.action == "login":
            _login(args.account)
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
