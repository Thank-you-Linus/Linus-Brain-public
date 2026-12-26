"""
Supabase Client for Linus Brain

This module handles all HTTP communication with Supabase.

Key responsibilities:
- Own the anonymous session of this home (signup, refresh, persistence)
- Register or reclaim the cloud instance of this installation
- Send light action data to Supabase tables
- Fetch automation rules, apps, activities and insights from Supabase
- Read the turn-on brightness learned per area (TK-994)
- Use async HTTP client (aiohttp) for non-blocking I/O

Destination and key (TK-194): the project URL and its publishable key are
constants of the integration (const.SUPABASE_URL / SUPABASE_PUBLIC_KEY),
never typed by the user. The publishable key is public and only opens
auth/v1/signup; every data request carries the access token of this home's
anonymous identity (`Authorization: Bearer <access_token>`), never the
public key as a Bearer.

Return contract (applies to every public data method, no exception):
- Read methods return None when the backend is unavailable, i.e. on any
  status other than 200 or on an unusable response. Never [] and never {}.
- Write methods return False when the backend is unavailable.
- [] and {} are reserved for "the cloud answered 200 with zero rows".
- Without an anonymous session (none yet, lost), or with the cloud disabled
  (trust contract not accepted, identity refused), reads return None and
  writes return False, without any I/O.

Consent per data category (TK-996): a write of a refusable category passes
its category to _send (category=...), which asks category_allowed, read on
every request. A refused category, or a category given without any
category_allowed (fail closed), is skipped like a disabled cloud: the write
returns False without any I/O. The identity, the sign of life, the reads and
the /auth/v1 calls carry no category: they are needed by the cloud service.

Callers rely on this distinction to decide whether to drop or keep their
local cache: an empty answer is authoritative, an unavailable backend is
not. A caller must therefore test `is None` BEFORE testing falsiness,
since {} and [] are falsy too.

Availability contract (this client is the SOLE owner of "Supabase is down"):
- No public method ever raises on a network failure. The HTTP helpers
  convert every unreachable backend into the sentinel status
  STATUS_UNAVAILABLE (0), which is never a 2xx, so every caller falls
  through to its own "unavailable" branch: None for a read, False for a write.
- is_available() reports the last known state. It flips to False on any
  unavailability and back to True as soon as one exchange succeeds.
- Circuit breaker: after FAILURE_THRESHOLD consecutive failures the circuit
  opens for CIRCUIT_COOLDOWN_SECONDS. While it is open, calls return the
  sentinel immediately, with no I/O at all, which keeps a burst of events
  from costing one 10 s timeout each. The window always expires, so the
  circuit can never stay open forever: the first call after expiry is the
  probe that closes it on success, or opens a new window on failure.
- On /auth/v1/*, a timeout, a 5xx or a 429 (rate limit) is an unavailability
  (the circuit keeps the signup from being hammered); any other 4xx means the
  server answered.

Unreachable is not refused: a refusal (PostgREST 42501 on the identity RPCs,
blocked installation, or an anonymous signup rejected by the Auth
configuration: CAPTCHA required, anonymous sign-ins disabled) raises
IdentityRefused with the raw reason, so the caller stops retrying instead of
looping on a server that answers.

- One client is built per config entry, so this state (and its circuit) is
  per config entry, never shared between them.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from ..const import (
    CONSENT_MANUAL_ACTIONS,
    SUPABASE_PUBLIC_KEY,
    SUPABASE_URL,
)
from .area_manager import valid_turn_on_brightness

_LOGGER = logging.getLogger(__name__)

RULES_TABLE = "area_automation_rules"
INSTANCES_TABLE = "ha_instances"
LIGHT_ACTIONS_TABLE = "light_actions"

# Data category of push_rules_for_instance (never called): outside the consent
# registry (const.CONSENT_CATEGORIES_REFUSABLE), so always refused (TK-996)
LOCAL_RULES_CATEGORY = "local_rules"

# Status returned by the HTTP helpers when the backend could not be reached
# (or no request could be sent). Never a 2xx, so every caller's status check
# falls through to its "Supabase unavailable" branch.
STATUS_UNAVAILABLE = 0

# Circuit breaker tuning. Three consecutive failures cost at most ~30 s of
# timeouts before the circuit opens; a 60 s window absorbs a burst of entity
# events while still re-detecting a returning backend in under a minute.
FAILURE_THRESHOLD = 3
CIRCUIT_COOLDOWN_SECONDS = 60

# The access token is refreshed when it expires in less than this.
REFRESH_MARGIN_SECONDS = 60

# PostgREST error code of a refused identity (unknown installation, wrong
# secret, blocked installation, one instance per identity): TK-193 contract.
PERMISSION_DENIED = "42501"

# Supabase Auth error codes meaning "the Auth configuration refuses the
# anonymous signup". Read from the body's error_code; see SIGNUP_REFUSAL_TEXTS
# for the fallback on the message text.
SIGNUP_REFUSAL_CODES = (
    "captcha_failed",
    "signup_disabled",
    "anonymous_provider_disabled",
)
SIGNUP_REFUSAL_TEXTS = (
    ("captcha", "captcha_failed"),
    ("anonymous sign-ins are disabled", "anonymous_provider_disabled"),
)

# Supabase Auth error codes meaning "this refresh token will never work
# again": the session is dropped and a new signup + reclaim follows.
SESSION_LOST_CODES = (
    "refresh_token_not_found",
    "refresh_token_already_used",
    "session_not_found",
)

# Outcomes of a session refresh
REFRESH_OK = "ok"
REFRESH_UNAVAILABLE = "unavailable"
REFRESH_LOST = "lost"


class IdentityRefused(Exception):
    """The cloud refused this installation's identity: not an outage."""

    def __init__(self, reason: str) -> None:
        """
        Initialize the refusal.

        Args:
            reason: Raw refusal code (e.g. "42501", "captcha_failed")
        """
        super().__init__(f"identity refused ({reason})")
        self.reason = reason


def _parse_body(text: str) -> Any:
    """Decode a JSON error body, falling back to the raw text."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _is_permission_denied(body: Any) -> bool:
    """Tell whether a PostgREST error body carries the 42501 code."""
    return isinstance(body, dict) and str(body.get("code")) == PERMISSION_DENIED


def classify_signup_refusal(status: int, body: Any) -> str:
    """
    Name the reason of a 4xx answer to the anonymous signup.

    Supabase documents the error codes but neither their HTTP status nor the
    exact body: classify by error_code first, then by the message text, and
    name anything else after its status.

    Args:
        status: HTTP status of the answer (a 4xx other than 429)
        body: Decoded JSON body, or the raw text

    Returns:
        A code of SIGNUP_REFUSAL_CODES, or "signup_<status>"
    """
    message = ""
    if isinstance(body, dict):
        code = body.get("error_code")
        if isinstance(code, str) and code in SIGNUP_REFUSAL_CODES:
            return code
        message = str(
            body.get("msg")
            or body.get("message")
            or body.get("error_description")
            or ""
        )
    elif isinstance(body, str):
        message = body

    lowered = message.lower()
    for needle, code in SIGNUP_REFUSAL_TEXTS:
        if needle in lowered:
            return code
    return f"signup_{status}"


def _session_from_auth_answer(data: Any) -> dict[str, Any] | None:
    """
    Extract the session fields from a signup / refresh answer.

    Args:
        data: Decoded JSON answer of auth/v1/signup or auth/v1/token

    Returns:
        Dictionary with access_token, refresh_token, expires_at (unix
        seconds) and user_id, or None if the answer is unusable
    """
    if not isinstance(data, dict):
        return None
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not access_token or not refresh_token:
        return None

    expires_at = data.get("expires_at")
    if not isinstance(expires_at, (int, float)):
        expires_in = data.get("expires_in")
        if not isinstance(expires_in, (int, float)):
            expires_in = 3600
        expires_at = dt_util.utcnow().timestamp() + expires_in

    user = data.get("user")
    user_id = user.get("id") if isinstance(user, dict) else None
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": float(expires_at),
        "user_id": user_id,
    }


class SupabaseClient:
    """
    Async HTTP client for Supabase REST API.

    This client:
    - Uses aiohttp for async HTTP requests
    - Holds this home's anonymous session and refreshes it
    - Sends light action data to Supabase tables
    - Fetches automation rules generated by AI
    """

    def __init__(
        self,
        hass: HomeAssistant,
        supabase_url: str = SUPABASE_URL,
        public_key: str = SUPABASE_PUBLIC_KEY,
        *,
        cloud_enabled: bool = True,
        on_session_change: (
            Callable[[dict[str, Any] | None], Awaitable[bool]] | None
        ) = None,
        category_allowed: Callable[[str], bool] | None = None,
    ) -> None:
        """
        Initialize the Supabase client.

        Args:
            hass: Home Assistant instance
            supabase_url: Supabase project URL (defaults to const.SUPABASE_URL)
            public_key: Publishable (public) key of the project, only used as
                the `apikey` header (defaults to const.SUPABASE_PUBLIC_KEY)
            cloud_enabled: False while the trust contract is not accepted
                or the identity is refused: every helper then returns STATUS_UNAVAILABLE without any I/O
            on_session_change: Coroutine persisting the session (or its
                removal, with None); returns True when persisted
            category_allowed: Tells whether a data category may be sent, read
                on every request (TK-996); None refuses every category
        """
        self.hass = hass
        self.supabase_url = supabase_url.rstrip("/")
        self.public_key = public_key
        self.cloud_enabled = cloud_enabled
        self.session = async_get_clientsession(hass)

        # Base URLs
        self.rest_url = f"{self.supabase_url}/rest/v1"
        self.auth_url = f"{self.supabase_url}/auth/v1"

        # Anonymous session of this home (access_token, refresh_token,
        # expires_at, user_id). Never logged.
        self._session: dict[str, Any] | None = None
        self._refresh_lock = asyncio.Lock()
        self._on_session_change = on_session_change
        self._category_allowed = category_allowed
        # True from a new signup until the identity is attached to it by a
        # successful register / reclaim: tells the identity pass to try a
        # reclaim with the stored recovery secret first.
        self.session_needs_attach = False

        # Availability state: owned exclusively by this client, mutated only
        # by _note_success() / _note_failure(), themselves called only from
        # the HTTP helpers.
        self._available = True
        self._consecutive_failures = 0
        self._circuit_open_until: datetime | None = None

    # ========================================================================
    # Availability state and circuit breaker
    # ========================================================================

    def is_available(self) -> bool:
        """
        Tell whether the backend is currently considered reachable.

        Synchronous on purpose: this is a memory read with no I/O, and making
        it async would lie about its cost to every caller.

        Returns:
            True while the last exchange reached Supabase, False since the
            last unavailability and until one call succeeds again
        """
        return self._available

    def _note_success(self) -> None:
        """Record a reached backend: close the circuit and clear the count."""
        self._available = True
        self._consecutive_failures = 0
        self._circuit_open_until = None

    def _note_failure(self) -> None:
        """Record an unavailability, opening the circuit past the threshold."""
        self._available = False
        self._consecutive_failures += 1

        if self._consecutive_failures >= FAILURE_THRESHOLD:
            self._circuit_open_until = dt_util.utcnow() + timedelta(
                seconds=CIRCUIT_COOLDOWN_SECONDS
            )

    def _note_http_status(self, status: int) -> None:
        """
        Record a non-2xx answer.

        A 5xx is an unavailability; a 4xx means the backend answered, so
        availability is restored even though the caller gets nothing usable.

        Args:
            status: HTTP status returned by the backend
        """
        if status >= 500:
            self._note_failure()
        else:
            self._note_success()

    def _circuit_is_open(self) -> bool:
        """
        Tell whether calls must be short-circuited right now.

        Returns:
            True while the cooldown window is still running. The window
            always expires, so the call right after it is the probe.
        """
        # Strict `<` on purpose: a call landing exactly at the deadline is
        # already outside the window. With a 60 s probe timer and a 60 s
        # cooldown, a circuit opened by a failing probe therefore lets the
        # very next tick through.
        return (
            self._circuit_open_until is not None
            and dt_util.utcnow() < self._circuit_open_until
        )

    def category_allowed(self, category: str) -> bool:
        """
        Tell whether the home accepted to send a data category (TK-996).

        Memory read, no I/O. Without any category_allowed callable, every
        category is refused (fail closed).

        Args:
            category: Category key (const.CONSENT_CATEGORIES_REFUSABLE)

        Returns:
            True when the category may be sent
        """
        if self._category_allowed is None:
            return False
        return self._category_allowed(category) is True

    def _skip_reason(self, operation: str, category: str | None = None) -> str | None:
        """
        Tell why a request must not be sent at all, logging it.

        Args:
            operation: Description of operation for logging
            category: Data category of a refusable write, None for a request
                needed by the cloud service

        Returns:
            The reason ("cloud disabled", "category refused", "circuit
            open"), or None to send
        """
        if not self.cloud_enabled:
            _LOGGER.debug(
                f"Skipping {operation}: cloud disabled (no consent or refused identity)"
            )
            return "cloud disabled"
        if category is not None and not self.category_allowed(category):
            _LOGGER.debug(f"Skipping {operation}: category {category} not accepted")
            return "category refused"
        if self._circuit_is_open():
            _LOGGER.warning(
                f"Skipping {operation}: Supabase circuit open until "
                f"{self._circuit_open_until}"
            )
            return "circuit open"
        return None

    # ========================================================================
    # Anonymous session
    # ========================================================================

    def has_session(self) -> bool:
        """Tell whether an anonymous session is held (memory read, no I/O)."""
        return self._session is not None

    @property
    def user_id(self) -> str | None:
        """Return the auth.users id of the anonymous identity, if any."""
        return (self._session or {}).get("user_id")

    def restore_session(self, stored: dict[str, Any]) -> None:
        """
        Adopt a session read from the local store (no I/O, no persistence).

        Args:
            stored: Record of InstanceStore.async_load()
        """
        session = _session_from_auth_answer(
            {
                "access_token": stored.get("access_token"),
                "refresh_token": stored.get("refresh_token"),
                "expires_at": stored.get("expires_at"),
                "user": {"id": stored.get("user_id")},
            }
        )
        if session is not None:
            self._session = session

    async def _persist_session(self) -> bool:
        """Persist the current session (or its removal) through the callback."""
        if self._on_session_change is None:
            return True
        try:
            return bool(await self._on_session_change(self._session))
        except Exception as err:  # pragma: no cover - the store never raises
            _LOGGER.warning(f"Failed to persist the anonymous session: {err}")
            return False

    def _auth_headers(self) -> dict[str, str]:
        """Headers of an /auth/v1 request: the public key only."""
        return {"apikey": self.public_key, "Content-Type": "application/json"}

    def _data_headers(self, access_token: str) -> dict[str, str]:
        """Headers of a data request: public key + this home's access token."""
        return {
            "apikey": self.public_key,
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }

    async def _auth_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 10,
        operation: str = "auth request",
    ) -> tuple[int, Any]:
        """
        Execute an /auth/v1 request, converting unavailability into a status.

        A timeout, a 5xx or a 429 is an unavailability (circuit counted); any
        other answer means the server was reached.

        Args:
            method: "get" or "post"
            path: Path under /auth/v1 (e.g. "/signup")
            payload: JSON body (POST only)
            params: Query parameters
            timeout: Request timeout in seconds
            operation: Description of operation for logging

        Returns:
            Tuple of (status_code, decoded body or text); status_code is
            STATUS_UNAVAILABLE when nothing could be exchanged; never raises
        """
        if self._skip_reason(operation) is not None:
            return (STATUS_UNAVAILABLE, None)

        kwargs: dict[str, Any] = {
            "params": params,
            "headers": self._auth_headers(),
            "timeout": aiohttp.ClientTimeout(total=timeout),
        }
        if method == "post":
            kwargs["json"] = payload if payload is not None else {}

        try:
            async with getattr(self.session, method)(
                f"{self.auth_url}{path}", **kwargs
            ) as response:
                status = response.status
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            _LOGGER.warning(f"Supabase auth unreachable during {operation}: {err}")
            self._note_failure()
            return (STATUS_UNAVAILABLE, None)
        except Exception as err:
            _LOGGER.error(f"Unexpected error during {operation}: {err}")
            return (STATUS_UNAVAILABLE, None)

        body = _parse_body(text)
        if status >= 500 or status == 429:
            _LOGGER.warning(f"Supabase auth unavailable during {operation}: {status}")
            self._note_failure()
        else:
            self._note_success()
        return (status, body)

    async def async_signup(self) -> bool:
        """
        Open a new anonymous session for this home (auth/v1/signup, body {}).

        The session is persisted right away, before any other request.

        Returns:
            True when a session is held and persisted, False when the
            authentication is unreachable or the session could not be saved

        Raises:
            IdentityRefused: The Auth configuration refuses the anonymous
                signup (CAPTCHA required, anonymous sign-ins disabled...)
        """
        status, body = await self._auth_request(
            "post", "/signup", payload={}, operation="anonymous signup"
        )

        if status == STATUS_UNAVAILABLE or status >= 500 or status == 429:
            return False

        if status in (200, 201):
            session = _session_from_auth_answer(body)
            if session is None:
                _LOGGER.warning("Anonymous signup answered without a usable session")
                return False
            self._session = session
            self.session_needs_attach = True
            _LOGGER.info("Opened a new anonymous session for this installation")
            if not await self._persist_session():
                _LOGGER.warning("Anonymous session could not be saved locally")
                return False
            return True

        raise IdentityRefused(classify_signup_refusal(status, body))

    async def _async_refresh_locked(self) -> str:
        """
        Refresh the session. Must be called with the refresh lock held.

        Returns:
            REFRESH_OK, REFRESH_UNAVAILABLE (session kept, try later) or
            REFRESH_LOST (session dropped: a new signup must follow)
        """
        if self._session is None:
            return REFRESH_LOST

        status, body = await self._auth_request(
            "post",
            "/token",
            payload={"refresh_token": self._session["refresh_token"]},
            params={"grant_type": "refresh_token"},
            operation="session refresh",
        )

        if status == STATUS_UNAVAILABLE or status >= 500 or status == 429:
            return REFRESH_UNAVAILABLE

        if status == 200:
            session = _session_from_auth_answer(body)
            if session is not None:
                self._session = session
                if not await self._persist_session():
                    _LOGGER.warning("Refreshed session could not be saved locally")
                return REFRESH_OK

        # Any other answer: this refresh token will never work again.
        code = body.get("error_code") if isinstance(body, dict) else None
        reason = code if code in SESSION_LOST_CODES else f"token_{status}"
        _LOGGER.warning(
            f"Anonymous session lost ({reason}): a new session will be opened"
        )
        self._session = None
        await self._persist_session()
        return REFRESH_LOST

    async def async_refresh_session(self, failed_token: str | None = None) -> str:
        """
        Refresh the session now (after a 401), once per rejected token.

        Args:
            failed_token: Access token the server rejected. When the session
                already holds another token, a concurrent call refreshed it.

        Returns:
            REFRESH_OK, REFRESH_UNAVAILABLE or REFRESH_LOST
        """
        async with self._refresh_lock:
            if self._session is None:
                return REFRESH_LOST
            if failed_token and self._session["access_token"] != failed_token:
                return REFRESH_OK
            return await self._async_refresh_locked()

    async def _async_access_token(self) -> str | None:
        """
        Return a usable access token, refreshing it near its expiry.

        Returns:
            The access token, or None when no session is held (none yet,
            lost) or an expired token could not be refreshed
        """
        if self._session is None:
            return None

        now = dt_util.utcnow().timestamp()
        if self._session["expires_at"] - now < REFRESH_MARGIN_SECONDS:
            async with self._refresh_lock:
                if (
                    self._session is not None
                    and self._session["expires_at"] - now < REFRESH_MARGIN_SECONDS
                ):
                    await self._async_refresh_locked()

        if self._session is None:
            return None
        if self._session["expires_at"] <= now:
            # Expired and not refreshed (auth unreachable): nothing to send.
            return None
        return self._session["access_token"]

    # ========================================================================
    # HTTP Helper Methods (reduce duplication)
    # ========================================================================

    async def _send(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 10,
        operation: str = "request",
        log_errors: bool = True,
        category: str | None = None,
    ) -> tuple[int, Any]:
        """
        Execute an authenticated data request (GET, POST or PATCH).

        A 401 triggers one session refresh and a single new attempt; a 401
        carrying 42501 is a refusal, returned as is.

        Args:
            method: "get", "post" or "patch"
            url: Full URL to request
            payload: JSON body (POST / PATCH)
            params: Query parameters
            timeout: Request timeout in seconds
            operation: Description of operation for logging
            log_errors: Log non-2xx responses
            category: Data category of a refusable write (TK-996), None for a
                request needed by the cloud service

        Returns:
            Tuple of (status_code, response_data); response_data is parsed
            JSON (or {} for a body-less success) on success, the error text
            otherwise; status_code is STATUS_UNAVAILABLE when the backend
            could not be reached, the circuit is open, the cloud is disabled,
            the category is not accepted or no session is held; never raises
        """
        if self._skip_reason(operation, category) is not None:
            return (STATUS_UNAVAILABLE, "request skipped")

        ok_statuses = {"get": (200,), "post": (200, 201, 204), "patch": (200, 204)}[
            method
        ]

        for attempt in (1, 2):
            token = await self._async_access_token()
            if token is None:
                _LOGGER.debug(f"Skipping {operation}: no anonymous session")
                return (STATUS_UNAVAILABLE, "no session")

            kwargs: dict[str, Any] = {
                "params": params,
                "headers": self._data_headers(token),
                "timeout": aiohttp.ClientTimeout(total=timeout),
            }
            if method != "get":
                kwargs["json"] = payload

            try:
                async with getattr(self.session, method)(url, **kwargs) as response:
                    status = response.status
                    if status in ok_statuses:
                        self._note_success()
                        if status == 204:
                            return (status, {})
                        if method == "post":
                            # Prefer: return=minimal lets PostgREST answer a
                            # 200/201 without any body: that is a success,
                            # not something to decode.
                            body = await response.read()
                            if not body:
                                return (status, {})
                            return (status, json.loads(body))
                        return (status, await response.json())
                    text = await response.text()

            except (TimeoutError, aiohttp.ClientError, OSError) as err:
                # asyncio.TimeoutError IS the builtin TimeoutError since 3.11
                # and never goes through aiohttp.ClientError, while a timeout
                # is the dominant failure mode of an unreachable backend.
                _LOGGER.warning(f"Supabase unreachable during {operation}: {err}")
                self._note_failure()
                return (STATUS_UNAVAILABLE, str(err))
            except Exception as err:
                # Client-side bug (undecodable body, bad payload): not an
                # unavailability, so it must not open the circuit nor flip
                # is_available() - the backend did answer.
                _LOGGER.error(f"Unexpected error during {operation}: {err}")
                return (STATUS_UNAVAILABLE, str(err))

            if (
                status == 401
                and attempt == 1
                and not _is_permission_denied(_parse_body(text))
                and await self.async_refresh_session(token) == REFRESH_OK
            ):
                continue

            if log_errors:
                _LOGGER.warning(f"Failed {operation} (status {status}): {text}")
            self._note_http_status(status)
            return (status, text)

        return (STATUS_UNAVAILABLE, "unreachable")  # pragma: no cover

    async def _http_get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 10,
        operation: str = "request",
        log_errors: bool = True,
    ) -> tuple[int, Any]:
        """
        Execute an authenticated HTTP GET request (see _send).

        Returns:
            Tuple of (status_code, response_data)
        """
        return await self._send(
            "get",
            url,
            params=params,
            timeout=timeout,
            operation=operation,
            log_errors=log_errors,
        )

    async def _http_post(
        self,
        url: str,
        payload: dict[str, Any],
        params: dict[str, Any] | None = None,
        timeout: int = 10,
        operation: str = "request",
        log_errors: bool = True,
        category: str | None = None,
    ) -> tuple[int, Any]:
        """
        Execute an authenticated HTTP POST request (see _send).

        Returns:
            Tuple of (status_code, response_data)
        """
        return await self._send(
            "post",
            url,
            payload=payload,
            params=params,
            timeout=timeout,
            operation=operation,
            log_errors=log_errors,
            category=category,
        )

    async def _http_patch(
        self,
        url: str,
        payload: dict[str, Any],
        params: dict[str, Any] | None = None,
        timeout: int = 10,
        operation: str = "request",
        category: str | None = None,
    ) -> tuple[int, Any]:
        """
        Execute an authenticated HTTP PATCH request (see _send).

        Returns:
            Tuple of (status_code, response_data)
        """
        return await self._send(
            "patch",
            url,
            payload=payload,
            params=params,
            timeout=timeout,
            operation=operation,
            category=category,
        )

    # ========================================================================
    # Identity (TK-193 contract)
    # ========================================================================

    async def _identity_rpc(
        self, url: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """
        Call register_instance / reclaim_instance.

        Args:
            url: Full RPC URL, written literally by the caller (the schema
                tests read the client's REST paths from the source)
            payload: Arguments (never logged: reclaim carries the secret)

        Returns:
            {"instance_id", "recovery_secret"} on success, None when the
            backend is unavailable or the session was lost on the way

        Raises:
            IdentityRefused: 42501 (unknown, blocked, wrong secret, one
                instance per identity), or any other 4xx but 401 and 429 (a
                session problem, a rate limit: unavailable, retried later)
        """
        rpc = url.rsplit("/", 1)[-1]
        status, data = await self._http_post(
            url,
            payload,
            operation=rpc,
            log_errors=False,
        )

        if status in (200, 201):
            if (
                isinstance(data, dict)
                and data.get("instance_id")
                and data.get("recovery_secret")
            ):
                return data
            _LOGGER.warning(f"{rpc} answered without an instance identity")
            return None

        if status == STATUS_UNAVAILABLE or status >= 500 or status == 429:
            return None

        body = _parse_body(data)
        if _is_permission_denied(body):
            raise IdentityRefused(PERMISSION_DENIED)
        if status == 401:
            # A session problem, not a refusal of this installation: lost on
            # the way (the next pass opens a new one) or its refresh failed
            # (auth unreachable, session kept). Retried at the next pass.
            return None
        raise IdentityRefused(f"{rpc}_{status}")

    async def register_instance(
        self, ha_installation_id: str, name: str
    ) -> dict[str, Any] | None:
        """
        Register this installation under the current anonymous identity.

        Called again by the current owner, it rotates the recovery secret.

        Args:
            ha_installation_id: HA core.uuid value
            name: Human-readable name of the instance

        Returns:
            {"instance_id", "recovery_secret"}, or None if unavailable

        Raises:
            IdentityRefused: The cloud refuses this installation
        """
        _LOGGER.info("Registering this installation with the cloud")
        return await self._identity_rpc(
            f"{self.rest_url}/rpc/register_instance",
            {"p_ha_installation_id": ha_installation_id, "p_name": name},
        )

    async def reclaim_instance(
        self, ha_installation_id: str, recovery_secret: str
    ) -> dict[str, Any] | None:
        """
        Re-attach this installation's instance to the current identity.

        Args:
            ha_installation_id: HA core.uuid value
            recovery_secret: Secret of the last register / reclaim

        Returns:
            {"instance_id", "recovery_secret"} (a new secret), or None if
            unavailable

        Raises:
            IdentityRefused: Wrong secret, unknown or blocked installation
        """
        _LOGGER.info("Reclaiming this installation's instance with its secret")
        return await self._identity_rpc(
            f"{self.rest_url}/rpc/reclaim_instance",
            {"p_ha_installation_id": ha_installation_id, "p_secret": recovery_secret},
        )

    async def instance_is_owned(self, instance_id: str) -> bool | None:
        """
        Tell whether the cloud attaches an instance to the current identity.

        Row level security only shows the caller's own instance, so an
        empty answer means "unknown to this identity" (orphan).

        Args:
            instance_id: The instance UUID kept locally

        Returns:
            True if visible, False if the cloud answers [] (orphan), None if
            unavailable
        """
        status, rows = await self._http_get(
            f"{self.rest_url}/{INSTANCES_TABLE}",
            params={"select": "instance_id", "instance_id": f"eq.{instance_id}"},
            operation="check instance ownership",
        )
        if status != 200 or not isinstance(rows, list):
            return None
        return bool(rows)

    # ========================================================================
    # Public API Methods
    # ========================================================================

    async def fetch_rules(self) -> list[dict[str, Any]] | None:
        """
        Fetch automation rules from Supabase.

        This method retrieves AI-generated automation rules from the database.
        Rules are expected to have a structure like:
        {
            "id": "rule_123",
            "area": "salon",
            "condition": "presence_detected = true",
            "action": "turn_on_lights",
            "confidence": 0.85,
            "created_at": "2025-10-22T21:00:00Z"
        }

        Returns:
            List of rule dictionaries ([] if the cloud has no rule),
            or None if Supabase is unavailable
        """
        url = f"{self.rest_url}/{RULES_TABLE}"

        # Add query parameters to filter active rules only
        params = {
            "active": "eq.true",
            "order": "created_at.desc",
            "limit": "100",
        }

        _LOGGER.debug("Fetching automation rules from Supabase")
        status, data = await self._http_get(url, params=params, operation="fetch rules")

        if status == 200:
            _LOGGER.debug(f"Fetched {len(data)} rules from Supabase")
            return data
        else:
            return None

    async def async_ping(self) -> bool:
        """
        Probe the backend with one light request and report its availability.

        Used by the cloud recovery timer so that a quiet house, which produces
        no other traffic, still detects the loss and the return of the cloud.
        With a session, one GET on ha_instances; without one (none yet, or
        lost), one GET on auth/v1/health. Read-only on the circuit: it never
        opens or closes it beyond what a regular call does, and sends nothing while the circuit is open or the cloud is disabled.

        Returns:
            True if the last exchange reached Supabase, False otherwise
            (including when the circuit is open and no request was sent)
        """
        if not self.cloud_enabled:
            return False

        if self._circuit_is_open():
            _LOGGER.debug(
                f"Cloud probe skipped: circuit open until {self._circuit_open_until}"
            )
            return False

        if self.has_session():
            await self._http_get(
                f"{self.rest_url}/{INSTANCES_TABLE}",
                params={"select": "instance_id", "limit": "1"},
                timeout=5,
                operation="cloud probe",
                log_errors=False,
            )
        else:
            await self._auth_request(
                "get", "/health", timeout=5, operation="cloud probe"
            )
        return self._available

    async def update_instance_last_seen(self, instance_id: str, day: date) -> bool:
        """
        Send the sign of life of an instance: the local day, without the hour.

        At most once per local calendar day: the coordinator, the only caller,
        reserves the day in the local store first (TK-995).

        Args:
            instance_id: The instance UUID
            day: Local calendar day of this Home Assistant

        Returns:
            True if successful, False otherwise
        """
        url = f"{self.rest_url}/{INSTANCES_TABLE}"

        params = {
            "instance_id": f"eq.{instance_id}",
        }

        payload = {"last_seen": day.isoformat()}

        _LOGGER.debug(f"Updating last_seen for instance: {instance_id}")

        status, _ = await self._http_patch(
            url, payload, params=params, operation="update instance last_seen"
        )

        if status in (200, 204):
            _LOGGER.debug(f"Successfully updated last_seen for instance: {instance_id}")
            return True
        else:
            return False

    async def send_light_action(self, data: dict[str, Any]) -> bool:
        """
        Send a light action to Supabase for AI learning.

        This method captures manual light actions with environmental context.

        Example payload:
        {
            "instance_id": "uuid-here",
            "area_id": "salon",
            "area": "Salon",
            "action_type": "turn_on",
            "entity_id": "light.salon_main",
            "old_state": {"state": "off"},
            "new_state": {"state": "on", "brightness": 255},
            "presence_detected": true,
            "illuminance": 45.2,
            "sun_elevation": 15.3,
            "hour": 18,
            "day_of_week": 1,
            "is_manual": true,
            "is_brain_correction": false,
            "context_id": "ha_event_context_id"
        }

        Args:
            data: Dictionary containing light action data

        Returns:
            True if successful, False otherwise
        """
        url = f"{self.rest_url}/{LIGHT_ACTIONS_TABLE}"

        _LOGGER.debug(
            f"Sending light action for {data.get('entity_id')} in {data.get('area_id', 'unknown')}"
        )

        status, _ = await self._http_post(
            url,
            data,
            operation="send light action",
            category=CONSENT_MANUAL_ACTIONS,
        )

        if status in (200, 201, 204):
            _LOGGER.debug(f"Successfully sent light action for {data.get('entity_id')}")
            return True
        else:
            return False

    def _transform_cloud_to_local(
        self, cloud_rows: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """
        Transform normalized cloud rules to local nested structure.

        Args:
            cloud_rows: List of normalized rule rows from Supabase

        Returns:
            Dictionary with structure:
            {
                "area_id": {
                    "area_id": "area_id",
                    "area_name": "Area Name",
                    "activity_rules": {
                        "none": {"conditions": [...], "actions": [...]},
                        "presence": {"conditions": [...], "actions": [...]}
                    }
                }
            }
        """
        local_rules: dict[str, dict[str, Any]] = {}

        for row in cloud_rows:
            area_id = row.get("area_id", "unknown")
            area_name = row.get("area_name", area_id.capitalize())
            activity_type = row.get("activity_type", "presence")
            conditions = row.get("conditions", [])
            actions = row.get("actions", [])

            if area_id not in local_rules:
                local_rules[area_id] = {
                    "area_id": area_id,
                    "area_name": area_name,
                    "activity_rules": {},
                }

            local_rules[area_id]["activity_rules"][activity_type] = {
                "conditions": conditions,
                "actions": actions,
            }

        return local_rules

    def _transform_local_to_cloud(
        self, local_rule: dict[str, Any], instance_id: str
    ) -> list[dict[str, Any]]:
        """
        Transform local nested structure to normalized cloud rows.

        Args:
            local_rule: Local rule dictionary with activity_rules structure
            instance_id: The instance UUID

        Returns:
            List of normalized rule dictionaries for Supabase
        """
        cloud_rows = []
        area_id = local_rule.get("area_id", "unknown")
        area_name = local_rule.get("area_name", area_id.capitalize())
        activity_rules = local_rule.get("activity_rules", {})

        for activity_type, rule_data in activity_rules.items():
            cloud_rows.append(
                {
                    "rule_id": f"{area_id}_{activity_type}",
                    "area_id": area_id,
                    "area_name": area_name,
                    "activity_type": activity_type,
                    "instance_id": instance_id,
                    "conditions": rule_data.get("conditions", []),
                    "actions": rule_data.get("actions", []),
                }
            )

        return cloud_rows

    async def fetch_rules_for_instance(
        self, instance_id: str
    ) -> dict[str, dict[str, Any]] | None:
        """
        Fetch automation rules for a specific instance from Supabase.

        Returns rules grouped by area and activity type.

        Args:
            instance_id: The instance UUID

        Returns:
            Dictionary with structure:
            {
                "salon": {
                    "area_id": "salon",
                    "area_name": "Salon",
                    "activity_rules": {
                        "none": {"conditions": [...], "actions": [...]},
                        "presence": {"conditions": [...], "actions": [...]}
                    }
                }
            }

            {} if the instance has no rule, None if Supabase is unavailable.
        """
        url = f"{self.rest_url}/active_area_rules"

        params = {
            "instance_id": f"eq.{instance_id}",
            "select": "*",
            "order": "area_id,activity_type",
        }

        _LOGGER.debug(f"Fetching rules for instance: {instance_id}")

        status, rules_list = await self._http_get(
            url, params=params, operation="fetch rules for instance"
        )

        if status == 200:
            _LOGGER.debug(f"Fetched {len(rules_list)} rules for instance {instance_id}")

            local_rules = self._transform_cloud_to_local(rules_list)

            _LOGGER.debug(
                f"Transformed rules into {len(local_rules)} areas with activity types"
            )
            return local_rules
        else:
            return None

    async def push_rules_for_instance(
        self, instance_id: str, rules: list[dict[str, Any]]
    ) -> bool:
        """
        Push local rules to Supabase using versioned storage.

        This method transforms local nested rules into normalized rows
        and creates new versions using the create_rule_version() function.

        Args:
            instance_id: The instance UUID
            rules: List of local rule dictionaries with activity_rules structure

        Returns:
            True if every row was pushed (including the "nothing to push"
            case), False if at least one row failed: a partial push means
            Supabase is partially unavailable
        """
        if not rules:
            _LOGGER.debug("No rules to push")
            return True

        _LOGGER.debug(f"Pushing {len(rules)} rules for instance: {instance_id}")

        success_count = 0
        total_count = 0
        for local_rule in rules:
            cloud_rows = self._transform_local_to_cloud(local_rule, instance_id)

            for cloud_row in cloud_rows:
                total_count += 1
                url = f"{self.rest_url}/rpc/create_rule_version"

                payload = {
                    "p_rule_id": cloud_row["rule_id"],
                    "p_area_id": cloud_row["area_id"],
                    "p_area_name": cloud_row["area_name"],
                    "p_activity_type": cloud_row["activity_type"],
                    "p_instance_id": cloud_row["instance_id"],
                    "p_conditions": cloud_row["conditions"],
                    "p_actions": cloud_row["actions"],
                    "p_rule_source": "local_default",
                }

                # Category outside the consent registry: always refused, so
                # this unused route sends nothing (TK-996)
                status, _ = await self._http_post(
                    url,
                    payload,
                    timeout=15,
                    operation="create rule version",
                    category=LOCAL_RULES_CATEGORY,
                )

                if status in (200, 201):
                    success_count += 1
                    _LOGGER.debug(f"Created version for {cloud_row['rule_id']}")

        if success_count == total_count:
            _LOGGER.info(
                f"Successfully pushed {success_count} rule versions to Supabase"
            )
            return True
        else:
            _LOGGER.warning(
                f"Pushed only {success_count}/{total_count} rule versions to Supabase"
            )
            return False

    async def get_rule_for_area(
        self, instance_id: str, area_id: str
    ) -> dict[str, Any] | None:
        """
        Fetch automation rule for a specific area.

        This method retrieves a single rule for the given area and instance.
        Useful for testing or selectively loading individual rules.

        Args:
            instance_id: The instance UUID
            area_id: The area identifier

        Returns:
            Rule dictionary, {} if the area has no rule, or None if
            Supabase is unavailable
        """
        url = f"{self.rest_url}/{RULES_TABLE}"

        params = {
            "area_id": f"eq.{area_id}",
            "instance_id": f"eq.{instance_id}",
            "active": "eq.true",
            "select": "*",
            "limit": "1",
        }

        _LOGGER.debug(f"Fetching rule for area {area_id} in instance {instance_id}")

        status, rules = await self._http_get(
            url, params=params, operation="fetch rule for area"
        )

        if status == 200:
            if rules:
                rule = rules[0]
                _LOGGER.debug(f"Found rule for area {area_id}")
                return rule
            else:
                _LOGGER.debug(f"No rule found for area {area_id}")
                return {}
        else:
            return None

    async def fetch_activity_types(
        self, activity_ids: list[str] | None = None
    ) -> dict[str, dict[str, Any]] | None:
        """
        Fetch activity types from Supabase.

        Args:
            activity_ids: Optional list of specific activity IDs to fetch.
                         If None, fetches all activities.

        Returns:
            Dictionary mapping activity_id to activity data:
            {
                "presence": {
                    "activity_id": "presence",
                    "activity_name": "Presence Detected",
                    "description": "...",
                    "detection_conditions": [...],
                    "duration_threshold_seconds": 0,
                    "timeout_seconds": 60,
                    "is_system": true
                }
            }

            {} if the cloud has no activity, None if Supabase is unavailable.
        """
        url = f"{self.rest_url}/activity_types"

        params = {"select": "*", "order": "activity_id"}

        if activity_ids:
            params["activity_id"] = f"in.({','.join(activity_ids)})"

        _LOGGER.debug(f"Fetching activity types: {activity_ids or 'all'}")

        status, activities_list = await self._http_get(
            url, params=params, operation="fetch activities"
        )

        if status == 200:
            activities_dict = {act["activity_id"]: act for act in activities_list}

            _LOGGER.debug(f"Fetched {len(activities_dict)} activity types")
            return activities_dict
        else:
            return None

    async def fetch_app_with_actions(
        self, app_id: str, version: str | None = None
    ) -> dict[str, Any] | None:
        """
        Fetch an app with all its activity actions.

        Args:
            app_id: The app identifier (e.g., "automatic_lighting")
            version: Optional version timestamp (ISO format).
                    If None, fetches latest version.

        Returns:
            App data with nested activity_actions:
            {
                "app_id": "automatic_lighting",
                "app_name": "Automatic Lighting",
                "description": "...",
                "required_domains": ["light"],
                "recommended_sensors": ["motion", "illuminance"],
                "created_at": "2025-10-26T12:00:00Z",
                "created_by": "system",
                "activity_actions": {
                    "presence": {
                        "activity_id": "presence",
                        "conditions": [...],
                        "actions": [...],
                        "logic": "and",
                        "description": "..."
                    },
                    "none": {...}
                }
            }

            {} if the app has no published version in the cloud, None if
            Supabase is unavailable (including when only the actions
            sub-fetch fails: an app without its actions is worse than no
            app at all, it would silently disable the automation).
        """
        if version:
            app_url = f"{self.rest_url}/automation_apps"
            app_params = {
                "app_id": f"eq.{app_id}",
                "created_at": f"eq.{version}",
                "select": "*",
                "limit": "1",
            }
        else:
            app_url = f"{self.rest_url}/rpc/get_latest_app_version"
            _LOGGER.debug(f"Getting latest version for app: {app_id}")

            status, version_timestamp = await self._http_post(
                app_url,
                {"p_app_id": app_id},
                operation=f"get latest version for {app_id}",
            )

            if status != 200:
                return None

            if not version_timestamp:
                _LOGGER.debug(f"No versions found for app: {app_id}")
                return {}

            app_url = f"{self.rest_url}/automation_apps"
            app_params = {
                "app_id": f"eq.{app_id}",
                "created_at": f"eq.{version_timestamp}",
                "select": "*",
                "limit": "1",
            }

        _LOGGER.debug(f"Fetching app: {app_id} (version: {version or 'latest'})")

        status, apps = await self._http_get(
            app_url, params=app_params, operation="fetch app"
        )

        if status != 200:
            return None

        if not apps:
            _LOGGER.debug(f"App not found: {app_id}")
            return {}

        app_data = apps[0]

        actions_url = f"{self.rest_url}/app_activity_actions"
        actions_params = {"app_id": f"eq.{app_id}", "select": "*"}

        _LOGGER.debug(f"Fetching actions for app: {app_id}")

        status, actions_list = await self._http_get(
            actions_url, params=actions_params, operation="fetch app actions"
        )

        if status != 200:
            # Returning the app without its actions would write a dead
            # automation into the local cache - report unavailability instead
            return None

        activity_actions = {
            action["activity_id"]: {
                "activity_id": action["activity_id"],
                "conditions": action.get("conditions", []),
                "actions": action["actions"],
                "on_exit": action.get("on_exit"),
                "logic": action.get("logic", "and"),
                "description": action.get("description"),
            }
            for action in actions_list
        }

        app_data["activity_actions"] = activity_actions

        _LOGGER.debug(
            f"Fetched app {app_id} with {len(activity_actions)} activity actions"
        )
        return app_data

    # NOTE: fetch_area_assignments() and assign_app_to_area() methods removed
    # Assignments are now managed by Home Assistant switches, not Supabase tables
    # See: /docs/APP_ASSIGNMENT_ARCHITECTURE.md

    async def fetch_area_insights(
        self, instance_id: str
    ) -> list[dict[str, Any]] | None:
        """
        Fetch insights for instance + all global defaults.

        Returns insights where:
        - instance_id matches OR instance_id IS NULL (globals)

        Args:
            instance_id: The instance UUID

        Returns:
            List of insight dictionaries with structure:
            {
                "id": "uuid",
                "instance_id": "uuid" | None,
                "area_id": "salon" | None,
                "insight_type": "dark_threshold_lux",
                "value": {"threshold": 200},
                "confidence": 0.85,
                "metadata": {...},
                "updated_at": "2025-10-27T23:30:00Z"
            }

            [] if the cloud has no insight, None if Supabase is unavailable.
        """
        url = f"{self.rest_url}/area_insights"

        params = {
            "or": f"(instance_id.eq.{instance_id},instance_id.is.null)",
            "select": "*",
            "order": "instance_id.nullslast,area_id.nullslast,insight_type",
        }

        _LOGGER.debug(f"Fetching area insights for instance: {instance_id}")

        status, insights = await self._http_get(
            url, params=params, operation="fetch insights"
        )

        if status == 200:
            _LOGGER.debug(
                f"Fetched {len(insights)} insights for instance {instance_id}"
            )
            return insights
        else:
            return None

    async def fetch_learned_turn_on_brightness(self) -> dict[str, int] | None:
        """
        Read the turn-on brightness the cloud learned for each area (TK-994).

        GET rpc/learned_turn_on_brightness (migration
        2026-12-24_00-00_learned_turn_on_brightness): the function reads the
        caller's own light actions only (SECURITY INVOKER, RLS), so no instance
        id is sent.

        Returns:
            {area_id: brightness_pct} on a 200 with a list (rows whose area or
            value is unusable are dropped, the value checked by
            valid_turn_on_brightness); {} on a 200 with no row (not enough
            adjustments anywhere); None when the value cannot be read: the
            migration is not applied (404), a timeout, a 5xx, no session, the
            cloud disabled, or a body that is not a list (the only case logged
            as an error: a bug, not an unavailability). An expected
            unavailability is a warning, a missing function a debug line.
        """
        url = f"{self.rest_url}/rpc/learned_turn_on_brightness"
        status, rows = await self._http_get(
            url, operation="fetch learned turn-on brightness", log_errors=False
        )

        if status == 200:
            if not isinstance(rows, list):
                # PostgREST always answers a list for a set-returning function:
                # anything else is a bug, not an unavailability
                _LOGGER.error(
                    "Learned turn-on brightness answered without a list of rows"
                )
                return None
            learned: dict[str, int] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                area_id = row.get("area_id")
                brightness = valid_turn_on_brightness(row.get("brightness_pct"))
                if isinstance(area_id, str) and area_id and brightness is not None:
                    learned[area_id] = brightness
            _LOGGER.debug(
                f"Fetched a learned turn-on brightness for {len(learned)} area(s)"
            )
            return learned

        if status == 404:
            _LOGGER.debug(
                "Learned turn-on brightness not available on the cloud yet (404)"
            )
        elif status != STATUS_UNAVAILABLE:
            _LOGGER.warning(f"Learned turn-on brightness not read (status {status})")
        return None
