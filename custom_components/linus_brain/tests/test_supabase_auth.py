"""
Unit tests for the anonymous session and the identity calls of SupabaseClient.

Covers TK-194:
- The anonymous signup sends {} with the public key only, and keeps the
  session it gets back (persisted right away)
- A signup refused by the Auth configuration (CAPTCHA, anonymous sign-ins
  disabled, any other 4xx) is a refusal, never an outage; a timeout, a 5xx
  or a 429 is an outage
- Data requests carry the public key and this home's access token; none is
  sent without a session
- A 401 triggers one refresh and one new attempt; a lost refresh token drops
  the session; a 401 carrying 42501 is a refusal, never refreshed
- register_instance / reclaim_instance follow the TK-193 contract, and the
  recovery secret is never logged; their 401 (session problem) and 429 are
  outages, never refusals
- instance_is_owned tells an orphan from an unreachable cloud
"""

import json
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ..const import SUPABASE_PUBLIC_KEY, SUPABASE_URL
from ..utils import supabase_client as supabase_client_module
from ..utils.supabase_client import (
    PERMISSION_DENIED,
    IdentityRefused,
    SupabaseClient,
    classify_signup_refusal,
)

BASE = "https://demo.supabase.co"
PUBLIC_KEY = "sb_publishable_test"
SECRET = "recovery-secret-never-logged"


def _session(offset: float = 3600, token: str = "access-1") -> dict:
    """Return a session expiring `offset` seconds from now."""
    return {
        "access_token": token,
        "refresh_token": f"refresh-of-{token}",
        "expires_at": datetime.now(UTC).timestamp() + offset,
        "user_id": "user-1",
    }


def _auth_answer(token: str = "access-2", expires_in: int = 3600) -> dict:
    """Return a signup / refresh answer as Supabase Auth sends it."""
    return {
        "access_token": token,
        "refresh_token": f"refresh-of-{token}",
        "expires_in": expires_in,
        "user": {"id": "user-2", "is_anonymous": True},
    }


class _Response:
    """aiohttp response double: text() serves the body, json() decodes it."""

    def __init__(self, status: int, payload=None, text: str | None = None) -> None:
        self.status = status
        self._text = text if text is not None else json.dumps(payload)
        self._payload = payload

    async def json(self):
        return self._payload if self._payload is not None else json.loads(self._text)

    async def text(self):
        return self._text

    async def read(self):
        return self._text.encode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _client(gets=None, posts=None, session=None, on_change=None) -> SupabaseClient:
    """Build a client whose aiohttp session is fully mocked."""
    with patch.object(
        supabase_client_module, "async_get_clientsession", return_value=MagicMock()
    ):
        client = SupabaseClient(
            MagicMock(), BASE, PUBLIC_KEY, on_session_change=on_change
        )
    http = MagicMock()
    http.get = MagicMock(side_effect=list(gets or []))
    http.post = MagicMock(side_effect=list(posts or []))
    http.patch = MagicMock(side_effect=[])
    client.session = http
    client._session = session
    return client


def _no_errors(caplog) -> list:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


class TestDefaults:
    """The client targets the project fixed by the integration."""

    def test_defaults_come_from_const(self):
        with patch.object(
            supabase_client_module, "async_get_clientsession", return_value=MagicMock()
        ):
            client = SupabaseClient(MagicMock())
        assert client.supabase_url == SUPABASE_URL
        assert client.public_key == SUPABASE_PUBLIC_KEY
        assert client.auth_url == f"{SUPABASE_URL}/auth/v1"


class TestSignup:
    """The anonymous signup."""

    async def test_signup_sends_an_empty_body_with_the_public_key_only(self):
        on_change = AsyncMock(return_value=True)
        client = _client(posts=[_Response(200, _auth_answer())], on_change=on_change)

        assert await client.async_signup() is True

        args, kwargs = client.session.post.call_args
        assert args[0] == f"{BASE}/auth/v1/signup"
        assert kwargs["json"] == {}
        assert kwargs["headers"]["apikey"] == PUBLIC_KEY
        assert "Authorization" not in kwargs["headers"]
        assert client.has_session()
        assert client.user_id == "user-2"
        assert client.session_needs_attach is True
        on_change.assert_awaited_once()
        assert on_change.await_args.args[0]["access_token"] == "access-2"

    def test_classification_reads_the_code_before_the_text(self):
        body = {"error_code": "signup_disabled", "msg": "captcha"}
        assert classify_signup_refusal(422, body) == "signup_disabled"

    async def test_unsaved_session_is_not_a_success(self):
        client = _client(
            posts=[_Response(200, _auth_answer())],
            on_change=AsyncMock(return_value=False),
        )

        assert await client.async_signup() is False

    @pytest.mark.parametrize(
        "status,body,reason",
        [
            (400, {"error_code": "captcha_failed", "msg": "x"}, "captcha_failed"),
            (422, {"error_code": "signup_disabled"}, "signup_disabled"),
            (
                422,
                {"error_code": "anonymous_provider_disabled"},
                "anonymous_provider_disabled",
            ),
            (400, {"msg": "captcha protection: request disallowed"}, "captcha_failed"),
            (
                422,
                {"message": "Anonymous sign-ins are disabled"},
                "anonymous_provider_disabled",
            ),
            (403, {"msg": "nope"}, "signup_403"),
            (400, "plain text", "signup_400"),
        ],
    )
    async def test_refused_signup_raises_with_its_reason(
        self, status, body, reason, caplog
    ):
        text = body if isinstance(body, str) else json.dumps(body)
        client = _client(posts=[_Response(status, text=text)])

        with pytest.raises(IdentityRefused) as refused:
            await client.async_signup()

        assert refused.value.reason == reason
        assert not client.has_session()
        assert client.is_available() is True
        assert _no_errors(caplog) == []

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_overloaded_auth_is_an_outage(self, status, caplog):
        client = _client(posts=[_Response(status, text="down")])

        assert await client.async_signup() is False
        assert client.is_available() is False
        assert _no_errors(caplog) == []

    async def test_unreachable_auth_is_an_outage(self, caplog):
        client = _client()
        client.session.post = MagicMock(side_effect=TimeoutError())

        assert await client.async_signup() is False
        assert client.is_available() is False
        assert _no_errors(caplog) == []

    async def test_no_consent_means_no_signup(self):
        client = _client()
        client.cloud_enabled = False

        assert await client.async_signup() is False
        client.session.post.assert_not_called()


class TestDataHeaders:
    """Data requests carry the home's token, and need a session."""

    async def test_read_carries_public_key_and_bearer(self):
        client = _client(gets=[_Response(200, [])], session=_session())

        assert await client.fetch_rules() == []

        headers = client.session.get.call_args.kwargs["headers"]
        assert headers["apikey"] == PUBLIC_KEY
        assert headers["Authorization"] == "Bearer access-1"

    async def test_nothing_is_sent_without_a_session(self):
        client = _client(session=None)

        assert await client.fetch_rules() is None
        assert await client.send_light_action({"entity_id": "light.x"}) is False
        client.session.get.assert_not_called()
        client.session.post.assert_not_called()

    async def test_token_near_expiry_is_refreshed_first(self):
        on_change = AsyncMock(return_value=True)
        client = _client(
            gets=[_Response(200, [])],
            posts=[_Response(200, _auth_answer("access-2"))],
            session=_session(offset=10),
            on_change=on_change,
        )

        assert await client.fetch_rules() == []

        args, kwargs = client.session.post.call_args
        assert args[0] == f"{BASE}/auth/v1/token"
        assert kwargs["params"] == {"grant_type": "refresh_token"}
        assert kwargs["json"] == {"refresh_token": "refresh-of-access-1"}
        headers = client.session.get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer access-2"
        on_change.assert_awaited_once()

    async def test_expired_token_and_auth_down_sends_nothing(self):
        client = _client(posts=[_Response(503, text="down")], session=_session(-10))

        assert await client.fetch_rules() is None
        client.session.get.assert_not_called()
        assert client.has_session()


class TestUnauthorized:
    """A 401 is refreshed once; a lost session is dropped."""

    async def test_401_refreshes_once_and_retries(self):
        client = _client(
            gets=[_Response(401, text='{"message":"JWT expired"}'), _Response(200, [])],
            posts=[_Response(200, _auth_answer("access-2"))],
            session=_session(),
            on_change=AsyncMock(return_value=True),
        )

        assert await client.fetch_rules() == []
        assert client.session.get.call_count == 2
        assert client.session.post.call_count == 1

    async def test_second_401_is_not_refreshed_again(self):
        client = _client(
            gets=[_Response(401, text="{}"), _Response(401, text="{}")],
            posts=[_Response(200, _auth_answer("access-2"))],
            session=_session(),
            on_change=AsyncMock(return_value=True),
        )

        assert await client.fetch_rules() is None
        assert client.session.get.call_count == 2
        assert client.session.post.call_count == 1

    async def test_lost_refresh_token_drops_the_session(self):
        on_change = AsyncMock(return_value=True)
        client = _client(
            gets=[_Response(401, text="{}")],
            posts=[_Response(400, text='{"error_code":"refresh_token_not_found"}')],
            session=_session(),
            on_change=on_change,
        )

        assert await client.fetch_rules() is None
        assert not client.has_session()
        on_change.assert_awaited_once_with(None)

    async def test_401_with_42501_is_never_refreshed(self):
        client = _client(
            gets=[_Response(401, text='{"code":"42501","message":"denied"}')],
            session=_session(),
        )

        assert await client.fetch_rules() is None
        client.session.post.assert_not_called()
        assert client.has_session()


class TestIdentityCalls:
    """register_instance / reclaim_instance / instance_is_owned."""

    async def test_register_sends_the_contract_arguments(self):
        answer = {"instance_id": "inst-1", "recovery_secret": SECRET}
        client = _client(posts=[_Response(200, answer)], session=_session())

        assert await client.register_instance("ha-uuid", "Maison") == answer

        args, kwargs = client.session.post.call_args
        assert args[0] == f"{BASE}/rest/v1/rpc/register_instance"
        assert kwargs["json"] == {"p_ha_installation_id": "ha-uuid", "p_name": "Maison"}

    async def test_reclaim_never_logs_the_secret(self, caplog):
        caplog.set_level(logging.DEBUG)
        answer = {"instance_id": "inst-1", "recovery_secret": "new-" + SECRET}
        client = _client(posts=[_Response(200, answer)], session=_session())

        assert await client.reclaim_instance("ha-uuid", SECRET) == answer

        args, kwargs = client.session.post.call_args
        assert args[0] == f"{BASE}/rest/v1/rpc/reclaim_instance"
        assert kwargs["json"] == {"p_ha_installation_id": "ha-uuid", "p_secret": SECRET}
        assert SECRET not in caplog.text

    @pytest.mark.parametrize("status", [401, 403])
    async def test_42501_is_a_refusal(self, status, caplog):
        client = _client(
            posts=[_Response(status, text='{"code":"42501","message":"no"}')],
            session=_session(),
        )

        with pytest.raises(IdentityRefused) as refused:
            await client.register_instance("ha-uuid", "Maison")

        assert refused.value.reason == PERMISSION_DENIED
        assert client.session.post.call_count == 1
        assert _no_errors(caplog) == []

    async def test_other_4xx_is_a_refusal_named_after_the_rpc(self):
        client = _client(
            posts=[_Response(400, text='{"code":"22P02"}')], session=_session()
        )

        with pytest.raises(IdentityRefused) as refused:
            await client.reclaim_instance("ha-uuid", SECRET)

        assert refused.value.reason == "reclaim_instance_400"

    @pytest.mark.parametrize("status", [500, 503])
    async def test_5xx_is_an_outage(self, status):
        client = _client(posts=[_Response(status, text="down")], session=_session())

        assert await client.register_instance("ha-uuid", "Maison") is None

    async def test_429_is_an_outage(self):
        client = _client(posts=[_Response(429, text="slow down")], session=_session())

        assert await client.register_instance("ha-uuid", "Maison") is None

    async def test_401_with_auth_down_is_an_outage_and_keeps_the_session(self):
        """RPC 401, refresh 503: session kept, nothing refused, retried later."""
        client = _client(
            posts=[
                _Response(401, text='{"message":"JWT expired"}'),
                _Response(503, text="auth down"),
            ],
            session=_session(),
            on_change=AsyncMock(return_value=True),
        )

        assert await client.register_instance("ha-uuid", "Maison") is None
        assert client.has_session()
        assert client.session.post.call_count == 2  # RPC, then the refresh

    async def test_answer_without_identity_is_not_a_success(self):
        client = _client(
            posts=[_Response(200, {"instance_id": "x"})], session=_session()
        )

        assert await client.register_instance("ha-uuid", "Maison") is None

    @pytest.mark.parametrize(
        "response,expected",
        [
            (_Response(200, [{"instance_id": "inst-1"}]), True),
            (_Response(200, []), False),
            (_Response(503, text="down"), None),
        ],
    )
    async def test_instance_is_owned(self, response, expected):
        client = _client(gets=[response], session=_session())

        assert await client.instance_is_owned("inst-1") is expected
        kwargs = client.session.get.call_args.kwargs
        assert kwargs["params"] == {
            "select": "instance_id",
            "instance_id": "eq.inst-1",
        }
