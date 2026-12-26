"""
Unit tests for SupabaseClient.

Tests the HTTP return contract:
- Every read returns None when Supabase is unavailable (status != 200)
- Every read returns [] or {} when the cloud answers 200 with zero row
- Every write returns False when Supabase is unavailable
- All HTTP traffic goes through the three _http_* helpers

And the availability contract:
- A network failure (timeout, ClientError) never propagates
- is_available() follows the last exchange
- The circuit breaker stops the I/O once the backend is down
- An unreachable backend logs no ERROR record

And the consent per data category (TK-996): a refused category, or a category
given to a client without category_allowed, is skipped without any I/O.
"""

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from freezegun import freeze_time

from ..const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONTRACT_ACCEPTED,
    CONSENT_MANUAL_ACTIONS,
)
from ..utils import supabase_client as supabase_client_module
from ..utils.consent import category_accepted
from ..utils.supabase_client import (
    CIRCUIT_COOLDOWN_SECONDS,
    FAILURE_THRESHOLD,
    SupabaseClient,
)

LOGGER_UNDER_TEST = "custom_components.linus_brain"
DAY = date(2026, 12, 24)

# A fresh anonymous session, valid for one hour from now.
SESSION = {
    "access_token": "access-token-1",
    "refresh_token": "refresh-token-1",
    "expires_at": datetime.now(UTC).timestamp() + 3600,
    "user_id": "user-1",
}

# The two ways an unreachable backend shows up inside the helpers. A timeout
# is the dominant one: it is the builtin TimeoutError and never passes through
# aiohttp.ClientError.
NETWORK_FAILURES = [TimeoutError, aiohttp.ClientError]


class _FakeResponse:
    """
    Minimal aiohttp response double usable as an async context manager.

    read() serves ``body`` when given (b"" = a 2xx without any body, as
    PostgREST answers under Prefer: return=minimal), else ``payload`` encoded
    as JSON.
    """

    def __init__(
        self, status: int, payload=None, text: str = "", body: bytes | None = None
    ) -> None:
        self.status = status
        self._payload = payload
        self._text = text
        self._body = body

    async def json(self):
        """Return the decoded JSON payload, failing like aiohttp on no body."""
        if self._body == b"":
            # A body-less 201 carries no Content-Type: aiohttp refuses it.
            raise aiohttp.ContentTypeError(MagicMock(), ())
        return self._payload

    async def text(self):
        """Return the raw body."""
        return self._text

    async def read(self):
        """Return the raw body bytes."""
        if self._body is not None:
            return self._body
        return json.dumps(self._payload).encode()

    async def __aenter__(self):
        """Enter the async context."""
        return self

    async def __aexit__(self, *exc):
        """Leave the async context without swallowing exceptions."""
        return False


class _UndecodableResponse(_FakeResponse):
    """Response that answers 200 but whose body is not valid JSON."""

    async def json(self):
        """Fail like aiohttp does on an unparsable body."""
        raise ValueError("unparsable body")

    async def read(self):
        """Return a body that is not valid JSON."""
        return b"<html>not json</html>"


def _allow_every_category(category: str) -> bool:
    """Accept every data category (the home ticked every box, TK-996)."""
    return True


def _make_client(
    gets=None, posts=None, patches=None, category_allowed=_allow_every_category
) -> SupabaseClient:
    """
    Build a SupabaseClient whose aiohttp session is fully mocked.

    Args:
        gets: Responses returned by successive session.get() calls
        posts: Responses returned by successive session.post() calls
            (auth/v1 POSTs included)
        patches: Responses returned by successive session.patch() calls
        category_allowed: Consent per data category given to the client
            (every category accepted by default; None refuses them all)

    Returns:
        A client that never touches the network
    """
    with patch.object(
        supabase_client_module, "async_get_clientsession", return_value=MagicMock()
    ):
        client = SupabaseClient(
            MagicMock(),
            "https://demo.supabase.co",
            "test-key",
            category_allowed=category_allowed,
        )

    session = MagicMock()
    session.get = MagicMock(side_effect=list(gets or []))
    session.post = MagicMock(side_effect=list(posts or []))
    session.patch = MagicMock(side_effect=list(patches or []))
    client.session = session
    # A held, fresh anonymous session: data requests carry its token.
    client._session = dict(SESSION)
    return client


def _break_network(client: SupabaseClient, failure: type[Exception]) -> None:
    """
    Make every HTTP verb of a client raise the given network failure.

    Args:
        client: Client built by _make_client()
        failure: Exception class raised at call time, inside the helper's try
    """
    client.session.get = MagicMock(side_effect=failure())
    client.session.post = MagicMock(side_effect=failure())
    client.session.patch = MagicMock(side_effect=failure())


# Every read method, with the arguments it needs
READ_METHODS = [
    ("fetch_rules", ()),
    ("fetch_rules_for_instance", ("inst-123",)),
    ("get_rule_for_area", ("inst-123", "salon")),
    ("fetch_activity_types", ()),
    ("fetch_app_with_actions", ("automatic_lighting",)),
    ("fetch_area_insights", ("inst-123",)),
]


class TestHelperRouting:
    """Test that no method builds its own aiohttp call."""

    def test_only_helpers_touch_the_session(self):
        """Test that self.session is used by _send and _auth_request only."""
        source = Path(supabase_client_module.__file__).read_text(encoding="utf-8")

        # _send (data, for _http_get/_post/_patch) and _auth_request (auth)
        assert source.count("self.session.") == 0
        assert source.count("getattr(self.session, method)") == 2


class TestUnavailableBackend:
    """Test the 'Supabase unavailable' branch of the return contract."""

    @pytest.mark.parametrize("method_name,args", READ_METHODS)
    async def test_read_returns_none_on_503(self, method_name, args):
        """Test that a 503 makes every read return None, never [] or {}."""
        client = _make_client(
            gets=[_FakeResponse(503, text="unavailable") for _ in range(3)],
            posts=[_FakeResponse(503, text="unavailable") for _ in range(3)],
        )

        result = await getattr(client, method_name)(*args)

        assert result is None

    async def test_send_light_action_returns_false_on_503(self):
        """Test that a 503 makes send_light_action return False."""
        client = _make_client(posts=[_FakeResponse(503, text="unavailable")])

        assert await client.send_light_action({"entity_id": "light.salon"}) is False

    async def test_update_instance_last_seen_returns_false_on_503(self):
        """Test that a 503 makes update_instance_last_seen return False."""
        client = _make_client(patches=[_FakeResponse(503, text="unavailable")])

        assert await client.update_instance_last_seen("inst-123", DAY) is False

    async def test_update_instance_last_seen_sends_the_day_without_the_hour(self):
        """Test that the sign of life carries the local day and nothing else."""
        client = _make_client(patches=[_FakeResponse(204)])

        assert await client.update_instance_last_seen("inst-123", DAY) is True

        call = client.session.patch.call_args
        assert call.kwargs["json"] == {"last_seen": "2026-12-24"}
        assert call.kwargs["params"] == {"instance_id": "eq.inst-123"}

    async def test_push_rules_returns_false_on_503(self):
        """Test that a 503 makes push_rules_for_instance return False."""
        client = _make_client(posts=[_FakeResponse(503, text="unavailable")])

        rules = [
            {
                "area_id": "salon",
                "area_name": "Salon",
                "activity_rules": {"movement": {"conditions": [], "actions": []}},
            }
        ]

        assert await client.push_rules_for_instance("inst-123", rules) is False

    async def test_push_rules_returns_false_on_partial_success(self):
        """Test that a partially pushed batch is reported as a failure."""
        client = _make_client(
            posts=[_FakeResponse(201, payload={}), _FakeResponse(503, text="down")]
        )

        rules = [
            {
                "area_id": "salon",
                "area_name": "Salon",
                "activity_rules": {
                    "movement": {"conditions": [], "actions": []},
                    "empty": {"conditions": [], "actions": []},
                },
            }
        ]

        assert await client.push_rules_for_instance("inst-123", rules) is False


class TestEmptyCloudAnswer:
    """Test the '200 with zero row' branch of the return contract."""

    @pytest.mark.parametrize("method_name,args", READ_METHODS)
    async def test_read_returns_empty_container_on_200(self, method_name, args):
        """Test that an empty 200 answer returns [] or {}, never None."""
        client = _make_client(
            gets=[_FakeResponse(200, payload=[]) for _ in range(3)],
            # Empty RPC answer = app without published version
            posts=[_FakeResponse(200, payload="") for _ in range(3)],
        )

        result = await getattr(client, method_name)(*args)

        assert result is not None
        assert result in ([], {})

    async def test_get_rule_for_area_without_rule_returns_empty_dict(self):
        """Test that an area without rule returns {} and not None."""
        client = _make_client(gets=[_FakeResponse(200, payload=[])])

        assert await client.get_rule_for_area("inst-123", "salon") == {}


class TestFetchAppWithActions:
    """Test the three exit points of fetch_app_with_actions."""

    async def test_rpc_unavailable_returns_none(self):
        """Test that a 503 on the version RPC returns None."""
        client = _make_client(posts=[_FakeResponse(503, text="down")])

        assert await client.fetch_app_with_actions("automatic_lighting") is None

    async def test_no_published_version_returns_empty_dict(self):
        """Test that an app without published version returns {}."""
        client = _make_client(posts=[_FakeResponse(200, payload=None)])

        assert await client.fetch_app_with_actions("automatic_lighting") == {}

    async def test_app_table_unavailable_returns_none(self):
        """Test that a 503 on the app table returns None."""
        client = _make_client(
            posts=[_FakeResponse(200, payload="2025-10-26T12:00:00Z")],
            gets=[_FakeResponse(503, text="down")],
        )

        assert await client.fetch_app_with_actions("automatic_lighting") is None

    async def test_app_absent_returns_empty_dict(self):
        """Test that an app absent from the cloud returns {}."""
        client = _make_client(
            posts=[_FakeResponse(200, payload="2025-10-26T12:00:00Z")],
            gets=[_FakeResponse(200, payload=[])],
        )

        assert await client.fetch_app_with_actions("automatic_lighting") == {}

    async def test_actions_unavailable_returns_none(self):
        """
        Test that a 503 on app_activity_actions alone returns None.

        The app itself answers 200: returning it without its actions would
        write a dead automatic_lighting into the local cache.
        """
        client = _make_client(
            posts=[_FakeResponse(200, payload="2025-10-26T12:00:00Z")],
            gets=[
                _FakeResponse(200, payload=[{"app_id": "automatic_lighting"}]),
                _FakeResponse(503, text="down"),
            ],
        )

        result = await client.fetch_app_with_actions("automatic_lighting")

        assert result is None

    async def test_full_app_is_returned_with_its_actions(self):
        """Test the nominal path: app + activity actions."""
        client = _make_client(
            posts=[_FakeResponse(200, payload="2025-10-26T12:00:00Z")],
            gets=[
                _FakeResponse(200, payload=[{"app_id": "automatic_lighting"}]),
                _FakeResponse(
                    200,
                    payload=[
                        {
                            "activity_id": "movement",
                            "conditions": [],
                            "actions": [{"service": "light.turn_on"}],
                        }
                    ],
                ),
            ],
        )

        result = await client.fetch_app_with_actions("automatic_lighting")

        assert result is not None
        assert "movement" in result["activity_actions"]


class TestNetworkFailureIsNotAnException:
    """Test that an unreachable backend never propagates out of the client."""

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    @pytest.mark.parametrize("method_name,args", READ_METHODS)
    async def test_read_returns_none_on_network_failure(
        self, method_name, args, failure
    ):
        """Test that every read returns None instead of raising."""
        client = _make_client()
        _break_network(client, failure)

        assert await getattr(client, method_name)(*args) is None

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    async def test_send_light_action_returns_false_on_network_failure(self, failure):
        """Test that send_light_action returns False instead of raising."""
        client = _make_client()
        _break_network(client, failure)

        assert await client.send_light_action({"entity_id": "light.salon"}) is False

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    async def test_update_instance_last_seen_returns_false_on_network_failure(
        self, failure
    ):
        """Test that update_instance_last_seen returns False instead of raising."""
        client = _make_client()
        _break_network(client, failure)

        assert await client.update_instance_last_seen("inst-123", DAY) is False

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    async def test_push_rules_returns_false_on_network_failure(self, failure):
        """Test that push_rules_for_instance returns False instead of raising."""
        client = _make_client()
        _break_network(client, failure)

        rules = [
            {
                "area_id": "salon",
                "area_name": "Salon",
                "activity_rules": {"movement": {"conditions": [], "actions": []}},
            }
        ]

        assert await client.push_rules_for_instance("inst-123", rules) is False


class TestAvailabilityState:
    """Test is_available(), the single owner of 'the backend is down'."""

    async def test_a_fresh_client_is_available(self):
        """Test that a client starts optimistic."""
        assert _make_client().is_available() is True

    async def test_failure_then_success_flips_availability_back(self):
        """Test the full cycle on a single client: down, then up again."""
        client = _make_client()
        client.session.get = MagicMock(side_effect=TimeoutError())

        assert await client.fetch_rules() is None
        assert client.is_available() is False

        client.session.get = MagicMock(side_effect=[_FakeResponse(200, payload=[])])

        assert await client.fetch_rules() == []
        assert client.is_available() is True

    async def test_server_error_marks_the_backend_unavailable(self):
        """Test that a 5xx counts as an unavailability."""
        client = _make_client(gets=[_FakeResponse(503, text="down")])

        assert await client.fetch_rules() is None
        assert client.is_available() is False

    async def test_client_error_status_keeps_the_backend_available(self):
        """Test that a 4xx means the backend answered, so it is reachable."""
        client = _make_client(gets=[_FakeResponse(400, text="bad request")])

        assert await client.fetch_rules() is None
        assert client.is_available() is True

    async def test_undecodable_body_does_not_open_the_circuit(self):
        """Test that a client-side bug is not an unavailability."""
        client = _make_client(gets=[_UndecodableResponse(200)])

        assert await client.fetch_rules() is None
        assert client.is_available() is True
        assert client._consecutive_failures == 0


class TestCircuitBreaker:
    """Test that a down backend stops costing one timeout per call."""

    async def test_open_circuit_returns_unavailability_without_any_io(self):
        """Test that the circuit opens after N failures, then closes again."""
        start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        with freeze_time(start) as frozen_time:
            client = _make_client()
            _break_network(client, TimeoutError)

            for _ in range(FAILURE_THRESHOLD):
                assert await client.fetch_rules() is None

            calls_when_opened = client.session.get.call_count
            assert calls_when_opened == FAILURE_THRESHOLD

            # Circuit open: reads and writes answer from memory only
            assert await client.fetch_rules() is None
            assert await client.instance_is_owned("inst-123") is None
            assert await client.send_light_action({"entity_id": "light.salon"}) is False
            assert await client.update_instance_last_seen("inst-123", DAY) is False

            assert client.session.get.call_count == calls_when_opened
            client.session.post.assert_not_called()
            client.session.patch.assert_not_called()

            # The first call after the window IS the probe
            frozen_time.tick(delta=timedelta(seconds=CIRCUIT_COOLDOWN_SECONDS + 1))
            client.session.get = MagicMock(side_effect=[_FakeResponse(200, payload=[])])

            assert await client.fetch_rules() == []
            assert client.session.get.call_count == 1
            assert client.is_available() is True

    async def test_a_failing_probe_opens_a_new_window(self):
        """Test that the circuit never stays open, and never closes on a failure."""
        start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        with freeze_time(start) as frozen_time:
            client = _make_client()
            _break_network(client, TimeoutError)

            for _ in range(FAILURE_THRESHOLD):
                await client.fetch_rules()

            frozen_time.tick(delta=timedelta(seconds=CIRCUIT_COOLDOWN_SECONDS + 1))

            # The probe goes out and fails: a new window starts
            assert await client.fetch_rules() is None
            assert client.session.get.call_count == FAILURE_THRESHOLD + 1

            assert await client.fetch_rules() is None
            assert client.session.get.call_count == FAILURE_THRESHOLD + 1


class TestPartialPushIsNotAnUnavailability:
    """Test the only write whose False can mean something else than 'down'."""

    async def test_partial_push_on_a_4xx_keeps_the_backend_available(self):
        """Test that a rejected row fails the push without flagging an outage."""
        client = _make_client(
            posts=[_FakeResponse(201, payload={}), _FakeResponse(400, text="rejected")]
        )

        rules = [
            {
                "area_id": "salon",
                "area_name": "Salon",
                "activity_rules": {
                    "movement": {"conditions": [], "actions": []},
                    "empty": {"conditions": [], "actions": []},
                },
            }
        ]

        assert await client.push_rules_for_instance("inst-123", rules) is False
        assert client.is_available() is True


class TestNoErrorLogWhenTheBackendIsDown:
    """Test that a full outage is reported as a warning, never as an error."""

    async def test_outage_scenario_logs_no_error_record(self, caplog):
        """Test timeout, ClientError and 503 across the three verbs."""
        caplog.set_level(logging.WARNING, logger=LOGGER_UNDER_TEST)

        client = _make_client()
        _break_network(client, TimeoutError)
        await client.fetch_rules()
        await client.send_light_action({"entity_id": "light.salon"})
        await client.update_instance_last_seen("inst-123", DAY)

        client = _make_client()
        _break_network(client, aiohttp.ClientError)
        await client.fetch_rules()
        await client.send_light_action({"entity_id": "light.salon"})
        await client.update_instance_last_seen("inst-123", DAY)

        client = _make_client(
            gets=[_FakeResponse(503, text="down")],
            posts=[_FakeResponse(503, text="down")],
            patches=[_FakeResponse(503, text="down")],
        )
        await client.fetch_rules()
        await client.send_light_action({"entity_id": "light.salon"})
        await client.update_instance_last_seen("inst-123", DAY)

        errors = [
            record
            for record in caplog.records
            if record.levelname == "ERROR" and record.name.startswith(LOGGER_UNDER_TEST)
        ]

        assert errors == []


class TestPostWithoutBody:
    """
    Test that a 2xx POST without any body is a success (TK-173).

    Prefer: return=minimal lets PostgREST answer 201 with an empty body. The
    row is in the database: decoding nothing must neither fail the write nor
    count as an unavailability for the circuit breaker.
    """

    async def test_send_light_action_201_without_body_is_a_success(self):
        """Test that an empty 201 makes send_light_action return True."""
        client = _make_client(posts=[_FakeResponse(201, body=b"")])

        assert await client.send_light_action({"entity_id": "light.salon"}) is True
        assert client.is_available() is True
        assert client._consecutive_failures == 0

    async def test_empty_200_and_201_return_an_empty_dict(self):
        """Test that _http_post returns (status, {}) on an empty 200/201."""
        client = _make_client(
            posts=[_FakeResponse(200, body=b""), _FakeResponse(201, body=b"")]
        )

        assert await client._http_post("https://x/rest/v1/t", {}) == (200, {})
        assert await client._http_post("https://x/rest/v1/t", {}) == (201, {})

    async def test_201_with_json_returns_the_data(self):
        """Test that a 201 carrying JSON still returns the decoded data."""
        client = _make_client(
            posts=[_FakeResponse(201, payload=[{"instance_id": "inst-123"}])]
        )

        assert await client._http_post("https://x/rest/v1/t", {}) == (
            201,
            [{"instance_id": "inst-123"}],
        )

    async def test_undecodable_body_is_not_an_unavailability(self):
        """Test that an unparsable 201 body neither raises nor opens the circuit."""
        client = _make_client(posts=[_UndecodableResponse(201)])

        status, _ = await client._http_post("https://x/rest/v1/t", {})

        assert status == supabase_client_module.STATUS_UNAVAILABLE
        assert client.is_available() is True
        assert client._consecutive_failures == 0


class TestAsyncPing:
    """Test the light active probe used by the cloud recovery timer."""

    async def test_ping_sends_one_light_get_and_reports_available(self):
        """Test exactly one GET on ha_instances, limit=1, circuit not bypassed."""
        client = _make_client(gets=[_FakeResponse(200, payload=[])])

        assert await client.async_ping() is True

        assert client.session.get.call_count == 1
        args, kwargs = client.session.get.call_args
        assert args[0] == "https://demo.supabase.co/rest/v1/ha_instances"
        assert kwargs["params"] == {"select": "instance_id", "limit": "1"}
        assert kwargs["timeout"].total == 5
        client.session.post.assert_not_called()
        client.session.patch.assert_not_called()

    async def test_ping_goes_through_the_regular_get(self):
        """Test that the probe goes through _http_get, like any read."""
        client = _make_client(gets=[_FakeResponse(200, payload=[])])

        with patch.object(client, "_http_get", wraps=client._http_get) as http_get:
            await client.async_ping()

        assert http_get.call_count == 1

    async def test_ping_without_session_asks_the_auth_health(self):
        """Test that a client without session probes auth/v1/health."""
        client = _make_client(gets=[_FakeResponse(200, payload={}, text="{}")])
        client._session = None

        assert await client.async_ping() is True
        args, kwargs = client.session.get.call_args
        assert args[0] == "https://demo.supabase.co/auth/v1/health"
        assert "Authorization" not in kwargs["headers"]

    async def test_ping_sends_nothing_without_consent(self):
        """Test that a client with the cloud disabled never probes."""
        client = _make_client()
        client.cloud_enabled = False

        assert await client.async_ping() is False
        client.session.get.assert_not_called()

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    async def test_ping_reports_unavailable_on_network_failure(self, failure):
        """Test that a timeout or network error makes the probe False."""
        client = _make_client()
        _break_network(client, failure)

        assert await client.async_ping() is False
        assert client.is_available() is False

    async def test_ping_reports_unavailable_on_503(self):
        """Test that a 5xx makes the probe False."""
        client = _make_client(gets=[_FakeResponse(503, text="down")])

        assert await client.async_ping() is False
        assert client.is_available() is False

    async def test_ping_treats_a_4xx_as_reachable(self):
        """Test that a 4xx answer means the backend is there."""
        client = _make_client(gets=[_FakeResponse(401, text="denied")])

        assert await client.async_ping() is True
        assert client.is_available() is True

    async def test_ping_sends_nothing_while_the_circuit_is_open(self, caplog):
        """Test that an open circuit means no I/O and no WARNING from the probe."""
        start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        with freeze_time(start):
            client = _make_client()
            _break_network(client, TimeoutError)
            for _ in range(FAILURE_THRESHOLD):
                await client.fetch_rules()
            calls_when_opened = client.session.get.call_count

            caplog.clear()
            caplog.set_level(logging.DEBUG, logger=LOGGER_UNDER_TEST)

            assert await client.async_ping() is False

            assert client.session.get.call_count == calls_when_opened
            assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    async def test_ping_resumes_once_the_window_has_expired(self):
        """Test that the first ping after the window is the real probe."""
        start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        with freeze_time(start) as frozen_time:
            client = _make_client()
            _break_network(client, TimeoutError)
            for _ in range(FAILURE_THRESHOLD):
                await client.fetch_rules()

            # `_circuit_is_open` compares with a strict `<`: at exactly the
            # cooldown the window is already closed, so a 60 s timer lets the
            # tick right after the opening through.
            frozen_time.tick(delta=timedelta(seconds=CIRCUIT_COOLDOWN_SECONDS))
            client.session.get = MagicMock(side_effect=[_FakeResponse(200, payload=[])])

            assert await client.async_ping() is True
            assert client.session.get.call_count == 1
            assert client.is_available() is True

    @pytest.mark.parametrize("failure", NETWORK_FAILURES)
    async def test_ping_logs_no_error_record(self, failure, caplog):
        """Test that neither a network failure nor a 503 logs at ERROR."""
        caplog.set_level(logging.DEBUG, logger=LOGGER_UNDER_TEST)

        client = _make_client(gets=[_FakeResponse(503, text="down")])
        await client.async_ping()
        client = _make_client()
        _break_network(client, failure)
        await client.async_ping()

        assert [r for r in caplog.records if r.levelname == "ERROR"] == []


def _entry(categories: dict | None, contract: bool = True) -> MagicMock:
    """A config entry double holding a contract consent and its categories."""
    entry = MagicMock()
    entry.data = {
        CONF_CONTRACT_ACCEPTED: contract,
        CONF_CONSENT_CATEGORIES: categories,
    }
    return entry


def _consent_of(entry: MagicMock):
    """The category_allowed callable the coordinator gives the client."""
    return lambda category: category_accepted(entry, category)


class TestConsentPerCategory:
    """A refused data category is skipped in _send, without any I/O (TK-996)."""

    def test_skip_reason_refused_category_logs_at_debug(self, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER_UNDER_TEST)
        client = _make_client(category_allowed=lambda category: False)

        assert client._skip_reason("op", CONSENT_MANUAL_ACTIONS) == "category refused"
        records = [r for r in caplog.records if "category" in r.getMessage()]
        assert [r.levelname for r in records] == ["DEBUG"]

    def test_skip_reason_without_callable_fails_closed(self):
        """A category given to a client without category_allowed is refused."""
        client = _make_client(category_allowed=None)

        assert client.category_allowed(CONSENT_MANUAL_ACTIONS) is False
        assert client._skip_reason("op", CONSENT_MANUAL_ACTIONS) == "category refused"

    def test_skip_reason_without_category_is_not_a_consent_matter(self):
        """Identity, sign of life and reads carry no category: never refused."""
        client = _make_client(category_allowed=None)

        assert client._skip_reason("op") is None

    def test_disabled_cloud_comes_first(self):
        client = _make_client(category_allowed=lambda category: False)
        client.cloud_enabled = False

        assert client._skip_reason("op", CONSENT_MANUAL_ACTIONS) == "cloud disabled"

    def test_only_true_accepts(self):
        """A truthy non-True answer is not an acceptance."""
        client = _make_client(category_allowed=lambda category: "yes")

        assert client.category_allowed(CONSENT_MANUAL_ACTIONS) is False

    async def test_refused_manual_actions_sends_no_light_action(self):
        entry = _entry({"manual_actions": False})
        client = _make_client(
            posts=[_FakeResponse(201)], category_allowed=_consent_of(entry)
        )

        assert await client.send_light_action({"entity_id": "light.x"}) is False
        client.session.post.assert_not_called()

    async def test_unused_rule_push_is_always_refused(self):
        """local_rules is outside the registry: refused even with all boxes ticked."""
        entry = _entry({"manual_actions": True})
        client = _make_client(
            posts=[_FakeResponse(200, {})], category_allowed=_consent_of(entry)
        )
        rules = [
            {
                "area_id": "salon",
                "area_name": "Salon",
                "activity_rules": {
                    "movement": {"conditions": [], "actions": [], "logic": "and"}
                },
            }
        ]

        assert await client.push_rules_for_instance("inst-1", rules) is False
        client.session.post.assert_not_called()

    async def test_accepted_category_is_sent(self):
        entry = _entry({"manual_actions": True})
        client = _make_client(
            posts=[_FakeResponse(201, body=b"")], category_allowed=_consent_of(entry)
        )

        assert await client.send_light_action({"entity_id": "light.x"}) is True
        client.session.post.assert_called_once()

    async def test_a_change_of_the_entry_applies_at_the_next_send(self):
        """category_allowed is read on every request, never cached."""
        entry = _entry({"manual_actions": True})
        client = _make_client(
            posts=[_FakeResponse(201, body=b""), _FakeResponse(201, body=b"")],
            category_allowed=_consent_of(entry),
        )
        assert await client.send_light_action({"entity_id": "light.x"}) is True

        entry.data = {
            CONF_CONTRACT_ACCEPTED: True,
            CONF_CONSENT_CATEGORIES: {"manual_actions": False},
        }

        assert await client.send_light_action({"entity_id": "light.x"}) is False
        assert client.session.post.call_count == 1

    async def test_needed_writes_ignore_the_categories(self):
        """The sign of life still goes when every category is refused."""
        entry = _entry({})
        client = _make_client(
            patches=[_FakeResponse(204)], category_allowed=_consent_of(entry)
        )

        assert await client.update_instance_last_seen("inst-1", DAY) is True
        client.session.patch.assert_called_once()
