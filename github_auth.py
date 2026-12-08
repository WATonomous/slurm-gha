"""
GitHub App authentication without HTTP: which credentials the daemon was given, the JWT that asks GitHub for an
installation token, and when that token must be replaced. GitHubClient sends the requests. A token or key never
appears in a message, a repr or a chained exception.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterable, MutableMapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from email.utils import parsedate_to_datetime

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from config import (
    APP_JWT_BACKDATE_S,
    APP_JWT_EXPIRES_IN_S,
    FIRST_WAIT_WITHOUT_RETRY_AFTER_S,
    INSTALLATION_TOKEN_LIFETIME_S,
    INSTALLATION_TOKEN_PERMISSIONS,
    INSTALLATION_TOKEN_REFRESH_MARGIN_S,
    INSTALLATION_TOKEN_UNUSABLE_MARGIN_S,
    LONGEST_WAIT_WITHOUT_RETRY_AFTER_S,
    NEW_TOKEN_REPLICATION_S,
)

PAT_VARIABLE = "GITHUB_ACCESS_TOKEN"
APP_VARIABLES = (
    "GITHUB_APP_CLIENT_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY_PATH",
)


class AuthSettingsInvalid(ValueError):
    """The daemon was given no usable credentials; it should not start."""


class TokenAnswerUnreadable(ValueError):
    """GitHub's answer to a token request holds no token the daemon can use."""


@dataclass(frozen=True)
class PersonalAccessToken:
    token: str = field(repr=False)


@dataclass(frozen=True)
class AppSettings:
    client_id: str  # the JWT's issuer; GitHub recommends the client ID over the App ID
    installation_id: int
    private_key_path: str
    # GITHUB_ACCESS_TOKEN was set as well and is not used; worth a log line while both are deployed
    ignored_personal_access_token: bool = False


@dataclass(frozen=True)
class InstallationToken:
    """One installation token and, by time.monotonic(), when it was received and how long it lasts."""

    value: str = field(repr=False)
    received_at: float
    lifetime_s: float

    @property
    def refresh_at(self) -> float:
        """When to replace it: INSTALLATION_TOKEN_REFRESH_MARGIN_S before it expires, and never before half its life,
        so that a token GitHub gives a short life is not replaced at every request."""
        lasts_s = max(
            self.lifetime_s - INSTALLATION_TOKEN_REFRESH_MARGIN_S, self.lifetime_s / 2
        )
        return self.received_at + lasts_s

    @property
    def usable_until(self) -> float:
        return self.received_at + self.lifetime_s - INSTALLATION_TOKEN_UNUSABLE_MARGIN_S


@dataclass(frozen=True)
class TokenState:
    """The token in use, if any, and the backoff after failed refreshes (time.monotonic())."""

    token: InstallationToken | None = None
    failed_refreshes: int = 0
    no_refresh_before: float = 0.0


def auth_settings_from_environment(
    environ: MutableMapping[str, str],
) -> PersonalAccessToken | AppSettings:
    """Removes every credential variable from environ, which sbatch copies into runner jobs, then: the App when all
    of APP_VARIABLES are set, else the personal access token. AuthSettingsInvalid when only some App variables are
    set, the installation ID is not a number, or nothing is set."""
    popped = {
        name: (environ.pop(name, None) or "").strip()
        for name in (PAT_VARIABLE, *APP_VARIABLES)
    }
    app_values = [popped[name] for name in APP_VARIABLES]
    if any(app_values):
        missing = [name for name in APP_VARIABLES if not popped[name]]
        if missing:
            raise AuthSettingsInvalid(
                f"GitHub App credentials are incomplete: {', '.join(missing)} not set"
            )
        client_id, installation_id, private_key_path = app_values
        if not installation_id.isdigit():
            raise AuthSettingsInvalid("GITHUB_APP_INSTALLATION_ID is not a number")
        return AppSettings(
            client_id,
            int(installation_id),
            private_key_path,
            ignored_personal_access_token=bool(popped[PAT_VARIABLE]),
        )
    if not popped[PAT_VARIABLE]:
        raise AuthSettingsInvalid(
            f"no GitHub credentials: set {PAT_VARIABLE} or all of {', '.join(APP_VARIABLES)}"
        )
    return PersonalAccessToken(popped[PAT_VARIABLE])


def read_private_key(path: str) -> rsa.RSAPrivateKey:
    """The App's private key, read anew at each refresh so that a rotated key is used without a restart.
    AuthSettingsInvalid if it cannot be read or is not an unencrypted RSA key in PEM."""
    try:
        data = pathlib.Path(path).read_bytes()
    except OSError as error:
        raise AuthSettingsInvalid(
            f"{path}: the GitHub App's private key cannot be read: {error.strerror}"
        ) from None
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        key = None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise AuthSettingsInvalid(
            f"{path}: not an unencrypted RSA private key in PEM, as GitHub issues"
        )
    return key


def app_jwt(client_id: str, private_key: rsa.RSAPrivateKey, now: float) -> str:
    """Pure: the JWT that authenticates as the App to request an installation token; now is time.time()."""
    payload = {
        "iat": int(now) - APP_JWT_BACKDATE_S,
        "exp": int(now) + APP_JWT_EXPIRES_IN_S,
        "iss": client_id,
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


def token_repository_names(full_names: Iterable[str]) -> list[str]:
    """Pure: the repository names a token request is narrowed to, from owner/name. ValueError unless every
    repository has one owner: an installation belongs to one account."""
    owners = set()
    names = set()
    for full_name in full_names:
        owner, separator, name = full_name.partition("/")
        if not separator or not owner or not name or "/" in name:
            raise ValueError(f"{full_name!r} is not owner/name")
        owners.add(owner.lower())
        names.add(name)
    if len(owners) != 1:
        raise ValueError(
            f"one installation token cannot cover the repositories of {len(owners)} owners"
        )
    return sorted(names)


def installation_token_request(
    api_root: str, installation_id: int, repository_names: list[str]
) -> tuple[str, dict]:
    """Pure: the URL and body of the token request, narrowed to the repositories served and to
    INSTALLATION_TOKEN_PERMISSIONS, whatever more the App was granted."""
    url = f"{api_root}/app/installations/{installation_id}/access_tokens"
    body = {
        "repositories": list(repository_names),
        "permissions": dict(INSTALLATION_TOKEN_PERMISSIONS),
    }
    return url, body


def token_from_answer(
    body: dict, date_header: str | None, received_at: float
) -> InstallationToken:
    """Pure: the token GitHub answered with. Its lifetime is expires_at less the answer's Date, both GitHub's
    clock, so the daemon's clock cannot shorten or stretch it; INSTALLATION_TOKEN_LIFETIME_S without a Date, and
    never more. Its length is not checked: GitHub's newer tokens vary in length. TokenAnswerUnreadable for a
    missing or unusable token or expires_at; the message never holds the token."""
    token = body.get("token")
    if not (
        isinstance(token, str)
        and token
        and token.isascii()
        and token.isprintable()
        and " " not in token
    ):
        raise TokenAnswerUnreadable("the answer holds no usable token")
    expires_at = _aware_datetime(body.get("expires_at"))
    if expires_at is None:
        raise TokenAnswerUnreadable("the answer gives no expires_at")
    lifetime_s = float(INSTALLATION_TOKEN_LIFETIME_S)
    answered_at = _http_date(date_header)
    if answered_at is not None:
        lifetime_s = min(lifetime_s, (expires_at - answered_at).total_seconds())
    if lifetime_s <= INSTALLATION_TOKEN_UNUSABLE_MARGIN_S:
        raise TokenAnswerUnreadable(
            f"the token expires {lifetime_s:.0f} s after GitHub answered"
        )
    return InstallationToken(token, received_at, lifetime_s)


def usable_token(state: TokenState, now: float) -> InstallationToken | None:
    """Pure: the token to send at now (time.monotonic()), or None when there is none or it is too close to expiry."""
    if state.token is None or now >= state.token.usable_until:
        return None
    return state.token


def wants_refresh(state: TokenState, now: float) -> bool:
    """Pure: whether to request a token at now: none is held or it is due for replacement, and no failed
    refresh's backoff lasts."""
    due = state.token is None or now >= state.token.refresh_at
    return due and now >= state.no_refresh_before


def after_refresh(token: InstallationToken) -> TokenState:
    """Pure: the state once GitHub gave a token; the backoff starts over."""
    return TokenState(token)


def after_failed_refresh(
    state: TokenState, now: float, wait_github_asks_for_s: float | None = None
) -> TokenState:
    """Pure: the state after a refresh failed at now. The old token is kept while it is usable; the next attempt
    waits as long as GitHub asked, or else FIRST_WAIT_WITHOUT_RETRY_AFTER_S doubling up to
    LONGEST_WAIT_WITHOUT_RETRY_AFTER_S."""
    failed = state.failed_refreshes + 1
    wait_s = wait_github_asks_for_s
    if wait_s is None:
        wait_s = min(
            FIRST_WAIT_WITHOUT_RETRY_AFTER_S * 2 ** (failed - 1),
            LONGEST_WAIT_WITHOUT_RETRY_AFTER_S,
        )
    return replace(state, failed_refreshes=failed, no_refresh_before=now + wait_s)


def response_to_rejected_token(token: InstallationToken, now: float) -> str:
    """Pure: what to do once, for a request GitHub refused with 401 at now: "wait" and send it again with the same
    token while the token is new enough that GitHub may not know it yet (NEW_TOKEN_REPLICATION_S), else "refresh"
    and send it with a new one. A second 401 for the same request is a stop, as for a personal access token."""
    if now - token.received_at < NEW_TOKEN_REPLICATION_S:
        return "wait"
    return "refresh"


def after_rejected_token(state: TokenState) -> TokenState:
    """Pure: the state once GitHub refused the token: it is not sent again, and a refresh is due now."""
    return replace(state, token=None, no_refresh_before=0.0)


def _aware_datetime(value: object) -> datetime | None:
    """An ISO 8601 time with its offset (GitHub's "2026-12-07T18:00:00Z"); None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _http_date(value: str | None) -> datetime | None:
    """An HTTP Date header as an aware time; None if it is missing or not one."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None
