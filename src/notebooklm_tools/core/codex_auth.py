"""Verify the selected Google account for the protected plugin."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from time import monotonic
from urllib.request import Request

import httpx

from notebooklm_tools.utils.config import get_auth_storage_mode, get_profile_dir

from .auth import AuthManager
from .auth_migration import read_operation_marker
from .cookie_rotation import cookie_jar_to_list
from .credential_store import StaleRevisionError, get_envelope_revision, get_profile_lock
from .exceptions import AuthenticationError

PROFILE = "automation"
BROWSER_BACKEND = "codex_firefox"
HOSTS = ("notebooklm.google.com", "notebook.google.com")
COOKIE_DOMAINS = {"google.com", *HOSTS}
_SIGN_IN_COOKIE_NAMES = ("SID", "__Secure-1PSID", "__Secure-3PSID")
_ACCOUNT_CHECK_TIMEOUT = 15.0
_MAX_EXPIRY_SECONDS = 253402300799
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


class SetupError(AuthenticationError):
    """An account check error with a message safe to show."""

    def __init__(self, message: str):
        super().__init__(message, hint="")


class SignInRequired(SetupError):
    """Google requires sign-in before it can verify the account."""


class AccountCheckUnavailable(SetupError):
    """The connection or Google service cannot complete the account check."""


class AccountCheckTimedOut(SetupError):
    """The time for the account check expired."""


@dataclass(frozen=True, repr=False)
class VerifiedAccount:
    """Account and session from one verified Notebook response."""

    email: str
    cookies: list[dict]
    csrf_token: str
    session_id: str
    build_label: str
    base_host: str
    revision: str | None = None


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
                "Google returned a different account. Sign in to the selected Google account."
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


def account_email(value: str | None) -> str:
    """Return the normalized email for the selected Google account."""
    if value is None or len(value) > 254 or not EMAIL.fullmatch(value) or not value.isprintable():
        raise SetupError("Enter the email address of the selected Google account.")
    return value.casefold()


def make_cookie_jar(rows: list[dict] | dict[str, str]) -> CookieJar:
    """Load only structured cookies for the allowed Google domains."""
    if not isinstance(rows, list) or not rows or len(rows) > 256:
        raise SetupError("The saved profile has no structured Google cookies.")

    jar = CookieJar(DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))
    for row in rows:
        if not isinstance(row, dict):
            raise SetupError("The saved profile has an invalid Google cookie.")
        domain = row.get("domain")
        if not isinstance(domain, str):
            raise SetupError("The saved profile has an invalid cookie domain.")
        if domain.removeprefix(".") not in COOKIE_DOMAINS:
            continue
        name, value = row.get("name"), row.get("value")
        path = row.get("path") or "/"
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(value, str)
            or not isinstance(path, str)
            or not path.startswith("/")
            or any(
                not item.isascii() or not item.isprintable() for item in (name, value, path) if item
            )
        ):
            raise SetupError("The saved profile has an invalid Google cookie.")
        expiry = row.get("expires")
        if expiry is not None:
            if type(expiry) not in (int, float) or not -1 <= expiry <= _MAX_EXPIRY_SECONDS:
                raise SetupError("Sign in again to replace a cookie with an invalid expiry time.")
            expiry = int(expiry) if expiry > 0 else None
        is_domain = domain.startswith(".")
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=is_domain,
                domain_initial_dot=is_domain,
                path=path,
                path_specified=True,
                secure=True,
                expires=expiry,
                discard=expiry is None,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None} if row.get("httpOnly") else {},
            )
        )
    if not len(jar):
        raise SetupError("The saved profile has no cookies for the allowed Google domains.")
    return jar


def has_session_candidate(rows: list[dict], preferred_host: str | None = None) -> bool:
    """Check locally for an unexpired session cookie that a Notebook host can receive."""
    candidates = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("name") in _SIGN_IN_COOKIE_NAMES and row.get("value")
    ]
    if not candidates:
        return False
    try:
        jar = make_cookie_jar(candidates)
    except SetupError:
        return False
    hosts = (preferred_host,) if preferred_host in HOSTS else HOSTS
    for host in hosts:
        target = Request(f"https://{host}/?authuser=0")
        jar.add_cookie_header(target)
        if target.has_header("Cookie"):
            return True
    return False


def _notebook_origin(url: httpx.URL) -> bool:
    return (
        url.scheme == "https"
        and url.host in HOSTS
        and url.port in {None, 443}
        and not url.userinfo
        and not url.fragment
    )


def _is_login_redirect(url: httpx.URL) -> bool:
    if _notebook_origin(url):
        return url.path == "/login" or url.path.startswith("/login/")
    return (
        url.scheme == "https"
        and url.host == "accounts.google.com"
        and url.port in {None, 443}
        and not url.userinfo
        and not url.fragment
    )


def apply_cookie_header(jar: CookieJar, request: httpx.Request) -> None:
    """Use the strict jar instead of the default HTTPX merge policy."""
    request.headers.pop("cookie", None)
    if not _notebook_origin(request.url):
        return
    header_request = Request(str(request.url))
    jar.add_cookie_header(header_request)
    header = header_request.get_header("Cookie")
    if header:
        request.headers["cookie"] = header


def cookie_client_options(jar: CookieJar, *, asynchronous: bool = False) -> dict:
    """Keep cookie scope when HTTPX copies the jar for a request."""

    def apply(request: httpx.Request) -> None:
        apply_cookie_header(jar, request)

    async def apply_async(request: httpx.Request) -> None:
        apply(request)

    return {
        "cookies": jar,
        "trust_env": False,
        "event_hooks": {"request": [apply_async if asynchronous else apply]},
    }


def _account_check_timeout(deadline: float | None) -> float:
    if deadline is None:
        return _ACCOUNT_CHECK_TIMEOUT
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise AccountCheckTimedOut("The Google account check timed out.")
    return min(_ACCOUNT_CHECK_TIMEOUT, remaining)


def check_google_account(
    rows: list[dict] | dict[str, str],
    expected_email: str,
    preferred_host: str | None = None,
    *,
    deadline: float | None = None,
) -> VerifiedAccount:
    """Check the account and read the session in one bounded GET sequence."""
    jar = make_cookie_jar(rows)
    host = preferred_host if preferred_host in HOSTS else HOSTS[0]
    url = httpx.URL(f"https://{host}/?authuser=0")
    try:
        with httpx.Client(
            **cookie_client_options(jar),
            follow_redirects=False,
            timeout=_account_check_timeout(deadline),
        ) as client:
            for _ in range(4):
                request_options = (
                    {} if deadline is None else {"timeout": _account_check_timeout(deadline)}
                )
                with client.stream("GET", url, **request_options) as response:
                    _account_check_timeout(deadline)
                    if response.is_redirect and response.headers.get("location"):
                        try:
                            target = url.join(response.headers["location"])
                        except (httpx.InvalidURL, ValueError):
                            raise SetupError(
                                "Google returned an unexpected Notebook redirect."
                            ) from None
                        if _is_login_redirect(target):
                            raise SignInRequired(
                                "The saved Google session expired. Sign in to the selected account again."
                            )
                        if not _notebook_origin(target) or target.path != "/":
                            raise SetupError("Google returned an unexpected Notebook redirect.")
                        url = target
                        continue
                    if response.status_code == 429:
                        raise SetupError("Google limited the account check. Try again later.")
                    if response.status_code == 401:
                        raise SignInRequired(
                            "Google rejected the saved session. Sign in to the selected account again."
                        )
                    if response.status_code != 200:
                        error = (
                            AccountCheckUnavailable
                            if 500 <= response.status_code < 600
                            else SetupError
                        )
                        raise error(
                            f"Google returned HTTP {response.status_code} during the account check."
                        )

                    body = bytearray()
                    for chunk in response.iter_bytes():
                        _account_check_timeout(deadline)
                        body.extend(chunk)
                        if len(body) > 4 * 1024 * 1024:
                            raise SetupError(
                                "The Google response exceeds the account check size limit."
                            )
                    try:
                        page = body.decode("utf-8")
                    except UnicodeDecodeError:
                        raise SetupError(
                            "The Notebook page has an invalid text encoding."
                        ) from None
                    if "landing-header-signin" in page:
                        raise SignInRequired(
                            "The saved Google session expired. Sign in to the selected account again."
                        )
                    csrf, session, build = _bootstrap(page, expected_email)
                    _account_check_timeout(deadline)
                    return VerifiedAccount(
                        expected_email,
                        cookie_jar_to_list(client.cookies, allowed_domains=COOKIE_DOMAINS),
                        csrf,
                        session,
                        build,
                        url.host,
                    )
    except httpx.RequestError:
        _account_check_timeout(deadline)
        raise AccountCheckUnavailable(
            "Could not reach Google to check the account. Check your connection."
        ) from None
    raise SetupError("Google returned too many redirects during the account check.")


def protected_revision(profile_name: str) -> str | None:
    """Read the revision only if protected storage can serve credentials."""
    directory = get_profile_dir(profile_name, create=False)
    if (
        get_auth_storage_mode(profile_name) != "protected"
        or (directory / "cookies.json").exists()
        or (directory / "auth.json").exists()
        or read_operation_marker(profile_name) is not None
    ):
        return None
    return get_envelope_revision(directory / "credentials.enc")


def load_verified_account(
    profile_name: str, *, expected_email: str | None = None
) -> VerifiedAccount:
    """Verify a protected credential revision before the MCP client uses it."""
    manager = AuthManager(profile_name)
    with get_profile_lock(profile_name):
        profile = manager.load_profile(require_protected=True)
    email = account_email(profile.email)
    if expected_email is not None and email != expected_email:
        raise SetupError("The protected profile uses a different Google account.")
    if (
        profile_name != PROFILE
        or profile.base_host not in HOSTS
        or profile.browser_backend != BROWSER_BACKEND
        or not profile.revision
    ):
        raise SetupError("Set up the selected Google account with the plugin login command.")

    verified = check_google_account(profile.cookies, email, profile.base_host)
    try:
        with get_profile_lock(profile_name):
            if profile.revision != protected_revision(profile_name):
                raise SetupError(
                    "The protected profile changed during the account check. Try again."
                )
            saved = manager.save_profile(
                cookies=verified.cookies,
                csrf_token=verified.csrf_token,
                session_id=verified.session_id,
                email=email,
                build_label=verified.build_label,
                base_host=verified.base_host,
                browser_backend=BROWSER_BACKEND,
                expected_revision=profile.revision,
                require_protected=True,
            )
    except StaleRevisionError:
        raise SetupError(
            "The protected profile changed during the account check. Try again."
        ) from None
    return replace(verified, revision=saved.revision)
