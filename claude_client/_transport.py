"""HTTP + auth core for talking to the Claude.ai web API.

Knows about sessions, headers, org resolution, and raw HTTP verbs. Knows nothing
about docs, projects, or conversations — that's the resource classes in `resources/`.
"""

import json
import os
from dataclasses import dataclass
from functools import cached_property
from http import HTTPStatus
from typing import Any

from curl_cffi import requests
from logger import get_logger

from ._answers import OrgsRefusedError, must_be_list, refuse
from ._outcome import listed_id
from .exceptions import AmbiguousOrgError, AuthError, CloudflareChallengeError, ForbiddenError
from .models import OrgDict

logger = get_logger(__name__)

# The addresses claude.ai lists for a file are site-relative ("/api/<org>/files/<uuid>/..."),
# so they're joined to the origin, not to BASE_URL.
CLAUDE_ORIGIN = "https://claude.ai"
BASE_URL = f"{CLAUDE_ORIGIN}/api"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
_IMPERSONATE = "chrome110"
_DEFAULT_TIMEOUT = 30  # seconds; guards against a hung connection blocking forever

_TOKEN_ERROR_MSG = (
    "Session token is invalid or expired. Refresh CLAUDE_SESSION_TOKEN from claude.ai."
)
_FORBIDDEN_ERROR_MSG = (
    "claude.ai returned 403 Forbidden. This may mean the account lacks permission for this "
    "resource. An invalid session token has its own error code, which this response doesn't "
    "carry."
)
_CLOUDFLARE_ERROR_MSG = (
    "Request was blocked by Cloudflare before reaching claude.ai — this is not a "
    "token problem, so refreshing CLAUDE_SESSION_TOKEN will not help. If you are "
    "on a VPN, try disabling it: VPN exit IPs commonly carry poor Cloudflare "
    "reputation and trigger the JS challenge on their own."
)
_UNKNOWN_BLOCK_ERROR_MSG = (
    "Request was blocked before reaching claude.ai (403, no recognizable claude.ai or "
    "Cloudflare response). This is not a token problem, so refreshing "
    "CLAUDE_SESSION_TOKEN will not help — likely a network-level block (proxy, VPN, or "
    "other middlebox) that this client doesn't have a specific diagnosis for."
)

# Substrings that only show up in Cloudflare's JS-challenge HTML, never in a
# claude.ai app response. "Just a moment" is confirmed against a live challenge
# capture (see tests/fixtures/cloudflare_challenge.html); the other two are
# documented Cloudflare block-page titles, not yet observed directly here.
_CHALLENGE_BODY_MARKERS = (
    "Just a moment",
    "cf-browser-verification",
    "Attention Required",
)


# `error.details.error_code` of the 403 every endpoint answers to an invalid token. Its
# `error.type` is a generic "permission_error" (probed live on 2026-12-29).
_INVALID_SESSION_CODE = "account_session_invalid"


def _is_invalid_session(resp: requests.Response) -> bool:
    """True if a 403 says the session token itself is invalid. False for any odd body."""
    try:
        body = resp.json()
    except (UnicodeDecodeError, ValueError):
        return False
    match body:
        case {"error": {"details": {"error_code": code}}}:
            return code == _INVALID_SESSION_CODE
    return False


def _is_app_layer_json(resp: requests.Response) -> bool:
    """True if `resp` looks like a real claude.ai JSON response.

    Used to positively identify the app layer on a 403, rather than negatively
    identifying Cloudflare — claude.ai itself sits behind Cloudflare, so
    Cloudflare-specific headers are present on legitimate app-layer responses
    too and can't be used as the primary signal. Callers should check
    `_is_cloudflare_challenge` first: Cloudflare's own WAF block responses can
    carry a JSON body too, so a JSON-shaped body alone doesn't rule out
    Cloudflare. An unrecognized response is treated as *not* the app layer, so
    it never gets misreported as a definite token problem.
    """
    if "application/json" not in resp.headers.get("content-type", ""):
        return False
    try:
        return isinstance(resp.json(), dict)
    except (UnicodeDecodeError, ValueError):
        return False


def _is_cloudflare_challenge(resp: requests.Response) -> bool:
    """True if `resp` is a Cloudflare challenge/block, not a claude.ai response.

    `cf-mitigated` is set by Cloudflare only when it actively intervenes, so its
    presence alone is conclusive. Otherwise require both the `server` header
    and a challenge marker in the body — `server: cloudflare` alone is present
    on every claude.ai response (it's the CDN in front of the whole site) and
    proves nothing by itself.
    """
    if resp.headers.get("cf-mitigated"):
        return True
    if resp.headers.get("server") != "cloudflare":
        return False
    try:
        body = resp.text
    except (UnicodeDecodeError, ValueError):
        return False
    return any(marker in body for marker in _CHALLENGE_BODY_MARKERS)


@dataclass(frozen=True, slots=True)
class AccountOrgs:
    """The ids of the account's organizations, by what their `capabilities` say."""

    with_chat: tuple[str, ...]  # with "chat" or "claude_pro": the ones that are pulled
    without_chat: tuple[str, ...]
    unreadable: tuple[str, ...]  # `capabilities` is missing, or isn't a list

    @property
    def skipped(self) -> tuple[str, ...]:
        """The ones a pull knows nothing about: they aren't asked for anything."""
        return self.without_chat + self.unreadable


class Transport:
    """Owns the session token and does raw HTTP + org resolution."""

    def __init__(self, session_token: str | None = None, *, org_id: str | None = None) -> None:
        token = session_token or os.getenv("CLAUDE_SESSION_TOKEN")
        if not token:
            raise ValueError("Session token required. Pass it or set CLAUDE_SESSION_TOKEN.")
        self._session_token = token
        self._cookie = f"sessionKey={token}"
        self._pinned_org_id = org_id

    # ------------------------------------------------------------------ auth

    @property
    def session_token(self) -> str:
        return self._session_token

    def update_token(self, session_token: str) -> None:
        self._session_token = session_token
        self._cookie = f"sessionKey={session_token}"
        # An explicit pin (self._pinned_org_id) survives a token refresh — the caller
        # said "this client is org X" regardless of which token is in use. Only the
        # auto-resolved org list, which can legitimately change with a new token, is
        # invalidated.
        self.__dict__.pop("account_orgs", None)

    def scoped(self, org_id: str) -> "Transport":
        """A transport sharing this account's token but pinned to a specific org."""
        return Transport(self._session_token, org_id=org_id)

    # ------------------------------------------------------------------- raw

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": _USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": "https://claude.ai/chats",
            "Content-Type": "application/json",
            "Origin": "https://claude.ai",
            "Connection": "keep-alive",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Cookie": self._cookie,
        }

    def _send_get(self, url: str, timeout: float = _DEFAULT_TIMEOUT) -> requests.Response:
        return requests.get(url, headers=self._headers(), impersonate=_IMPERSONATE, timeout=timeout)

    def get(self, url: str) -> requests.Response:
        resp = self._send_get(url)
        self._check_auth(resp)
        resp.raise_for_status()
        return resp

    def download(self, url: str, *, timeout: float = _DEFAULT_TIMEOUT) -> requests.Response:
        """
        Like `get`, for a file instead of an API call.

        A file's 403 needn't carry the JSON body an API error has, so here a 403 with no
        sign of Cloudflare or of an invalid token only costs that file, instead of being an
        unrecognized block. The error's `by_claude` says if the refusal is claude.ai's own.

        `timeout` is in seconds and covers the whole transfer, not just the wait for it.
        """
        resp = self._send_get(url, timeout)
        if (
            resp.status_code == HTTPStatus.FORBIDDEN
            and not _is_cloudflare_challenge(resp)
            and not _is_invalid_session(resp)
        ):
            raise ForbiddenError(_FORBIDDEN_ERROR_MSG, by_claude=_is_app_layer_json(resp))
        self._check_auth(resp)
        resp.raise_for_status()
        return resp

    def post(self, url: str, payload: dict[str, Any]) -> requests.Response:
        resp = requests.post(
            url,
            headers=self._headers(),
            data=json.dumps(payload),
            impersonate=_IMPERSONATE,
            timeout=_DEFAULT_TIMEOUT,
        )
        self._check_auth(resp)
        resp.raise_for_status()
        return resp

    def put(self, url: str, payload: dict[str, Any]) -> requests.Response:
        resp = requests.put(
            url,
            headers=self._headers(),
            data=json.dumps(payload),
            impersonate=_IMPERSONATE,
            timeout=_DEFAULT_TIMEOUT,
        )
        self._check_auth(resp)
        resp.raise_for_status()
        return resp

    def delete(self, url: str) -> requests.Response:
        resp = requests.delete(
            url, headers=self._headers(), impersonate=_IMPERSONATE, timeout=_DEFAULT_TIMEOUT
        )
        self._check_auth(resp)
        resp.raise_for_status()
        return resp

    def _check_auth(self, resp: requests.Response) -> None:
        if resp.status_code == HTTPStatus.UNAUTHORIZED:
            raise AuthError(_TOKEN_ERROR_MSG)
        if resp.status_code == HTTPStatus.FORBIDDEN:
            # Cloudflare evidence checked first: a Cloudflare-intervened response can
            # still carry a JSON body (e.g. its WAF block format), which would
            # otherwise slip past as "app-layer" and get misreported as a token error.
            if _is_cloudflare_challenge(resp):
                raise CloudflareChallengeError(_CLOUDFLARE_ERROR_MSG, status_code=resp.status_code)
            if _is_invalid_session(resp):
                raise AuthError(_TOKEN_ERROR_MSG)
            if _is_app_layer_json(resp):
                raise ForbiddenError(_FORBIDDEN_ERROR_MSG, by_claude=True)
            raise CloudflareChallengeError(_UNKNOWN_BLOCK_ERROR_MSG, status_code=resp.status_code)
        # A real 503/429 from claude.ai's own app layer falls through untouched;
        # raise_for_status() reports it as the HTTP error it actually is.
        if resp.status_code in (
            HTTPStatus.SERVICE_UNAVAILABLE,
            HTTPStatus.TOO_MANY_REQUESTS,
        ) and _is_cloudflare_challenge(resp):
            raise CloudflareChallengeError(_CLOUDFLARE_ERROR_MSG, status_code=resp.status_code)

    # ------------------------------------------------------------------- org

    def list_organizations(self) -> list[OrgDict]:
        resp = self.get(f"{BASE_URL}/organizations")
        orgs = must_be_list(resp.json(), "the organizations", OrgsRefusedError)
        if not all(isinstance(org, dict) for org in orgs):
            refuse("claude.ai sent the organizations, but one isn't an object", OrgsRefusedError)
        return orgs

    @cached_property
    def account_orgs(self) -> AccountOrgs:
        """Every org on this account, by whether it has chat.

        Cached: an account's org membership doesn't change within a client's lifetime,
        and this backs both `org_id` and `chat_capable_org_ids()` — without caching,
        checking the org count before resolving `org_id` fetches the org list twice.
        """
        with_chat, without_chat, unreadable = [], [], []
        for org in self.list_organizations():
            org_id = listed_id(org)
            capabilities = org.get("capabilities")
            if not isinstance(capabilities, list):
                logger.warning(
                    "Skipping organization %s: claude.ai sent it without a list of capabilities",
                    org_id,
                )
                unreadable.append(org_id)
            elif "chat" in capabilities or "claude_pro" in capabilities:
                with_chat.append(org_id)
            else:
                without_chat.append(org_id)
        return AccountOrgs(tuple(with_chat), tuple(without_chat), tuple(unreadable))

    def chat_capable_org_ids(self) -> list[str]:
        return list(self.account_orgs.with_chat)

    @property
    def org_id(self) -> str:
        """
        The org this transport is scoped to.

        Returns the explicit pin if one was given (`org_id=` at construction, or via
        `scoped()`). Otherwise resolves from the account's chat-capable orgs — but only
        when there is exactly one; on a multi-org account with no pin, which org to use
        is ambiguous and this raises `AmbiguousOrgError` rather than silently guessing
        the first one (see docs/bugs/org-scoping-resource-methods.md). Callers hitting
        this should use `ClaudeClient.for_project(project_id)` or `.scoped(org_id)`.
        """
        if self._pinned_org_id is not None:
            return self._pinned_org_id
        org_ids = self.account_orgs.with_chat
        if len(org_ids) == 0:
            problem = "No org found with 'chat' or 'claude_pro' capabilities"
            if unreadable := self.account_orgs.unreadable:
                refuse(
                    f"{problem}, but these couldn't be read: {', '.join(unreadable)}",
                    OrgsRefusedError,
                )
            raise ValueError(f"{problem}.")
        if len(org_ids) > 1:
            raise AmbiguousOrgError(
                f"Account has {len(org_ids)} chat-capable orgs and no org is "
                "pinned; use client.for_project(project_id) or client.scoped(org_id)."
            )
        return org_ids[0]
