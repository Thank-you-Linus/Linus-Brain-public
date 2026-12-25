"""
Tests of the consent reauth reload and of concurrent identity requests (TK-929).

Accepting the trust contract through the reauth flow of an entry without
consent must reload that entry once, through Home Assistant's config entry
manager, and ask the cloud for one identity. Two setups of the same
installation running at the same time (two coordinators) must not end in a
refusal: the identity requests are serialized per Home Assistant, and the
second one adopts the identity the first one saved.

The cloud double models what the production database does: each anonymous
signup is a distinct user, and register_instance refuses (42501) an
installation already attached to another user.
"""

import asyncio
import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from ..config_flow import _build_options
from ..const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONTRACT_ACCEPTED,
    CONF_CONTRACT_ACCEPTED_AT,
    CONF_CONTRACT_VERSION,
    CONFIG_ENTRY_VERSION,
    CONTRACT_VERSION,
    DOMAIN,
)
from .test_degraded_mode import (
    CLOUD_HEALTH_ID,
    INSTANCE_ID,
    FakeCloud,
    _FakeResponse,
    _integration_module,
)

HA_UUID = "ha-installation-uuid-reauth"
SETUP_LOG = "Setting up Linus Brain integration"


class _YieldingResponse(_FakeResponse):
    """A response that hands the loop over once, like a real network answer."""

    async def __aenter__(self) -> "_YieldingResponse":
        await asyncio.sleep(0)
        return self


class OwnershipCloud(FakeCloud):
    """
    FakeCloud whose anonymous users are distinct and own the installation row.

    Each signup creates a new user (`anon-<n>`, token `access-anon-<n>`).
    register_instance attaches the installation to the caller when it belongs
    to no one, rotates the secret when the caller already owns it, and answers
    42501 when another user owns it. reclaim_instance (the recovery secret)
    attaches it to the caller whoever owned it. ha_instances only lists the
    row to its owner.
    """

    def __init__(self) -> None:
        super().__init__()
        self.owner: str | None = None
        self._caller: str | None = None

    def _capture(self, kwargs: dict[str, Any]) -> None:
        auth = (kwargs.get("headers") or {}).get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        self._caller = token.removeprefix("access-") if token else None

    def get(self, url: str, params: dict[str, Any] | None = None, **kw: Any):
        self._capture(kw)
        return super().get(url, params=params, **kw)

    def post(self, url: str, json: Any = None, params: Any = None, **kw: Any):
        self._capture(kw)
        return super().post(url, json=json, params=params, **kw)

    def patch(self, url: str, json: Any = None, params: Any = None, **kw: Any):
        self._capture(kw)
        return super().patch(url, json=json, params=params, **kw)

    def _route(self, verb: str, path: str, body: Any) -> _FakeResponse:
        if path == "/auth/v1/signup":
            self.signups += 1
            user = f"anon-{self.signups}"
            return _YieldingResponse(
                200,
                {
                    "access_token": f"access-{user}",
                    "refresh_token": f"refresh-{user}",
                    "expires_in": 3600,
                    "user": {"id": user, "is_anonymous": True},
                },
            )
        if path in ("rpc/register_instance", "rpc/reclaim_instance"):
            if path == "rpc/register_instance" and self.owner not in (
                None,
                self._caller,
            ):
                return _YieldingResponse(
                    401, {"code": "42501", "message": "permission denied"}
                )
            self.owner = self._caller
            return _YieldingResponse(
                200, {"instance_id": INSTANCE_ID, "recovery_secret": "secret-x"}
            )
        if path == "ha_instances":
            rows = [{"instance_id": INSTANCE_ID}] if self._caller == self.owner else []
            return _YieldingResponse(200, rows)
        response = super()._route(verb, path, body)
        return _YieldingResponse(response.status, response._payload, response._text)

    def requests(self, path: str) -> int:
        """Return how many requests reached a REST path."""
        return sum(1 for call in self.journal if call["path"] == path)


@pytest.fixture
def reauth_hass(
    hass: HomeAssistant, expose_repo_integration: None, tmp_path: Any
) -> HomeAssistant:
    """A Home Assistant whose installation id is known, with a private config dir."""
    hass.config.config_dir = str(tmp_path)
    hass.data["core.uuid"] = HA_UUID
    return hass


@pytest.fixture
def cloud() -> Any:
    """The ownership cloud, served for the whole test (setup and reloads)."""
    fake = OwnershipCloud()
    with patch.object(
        _integration_module("utils.supabase_client"),
        "async_get_clientsession",
        return_value=fake,
    ):
        yield fake


async def _unload_all(hass: HomeAssistant) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _setups(caplog: pytest.LogCaptureFixture) -> int:
    return sum(1 for record in caplog.records if record.getMessage() == SETUP_LOG)


def _count(caplog: pytest.LogCaptureFixture, text: str) -> int:
    return sum(1 for record in caplog.records if text in record.getMessage())


class TestConsentReauthReload:
    """Accepting the contract by the reauth reloads the entry once."""

    async def test_accepting_reloads_once_with_one_identity(
        self, reauth_hass, cloud, caplog
    ):
        """One setup, one signup, one register, identity ok, no error."""
        caplog.set_level(logging.INFO)
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=HA_UUID,
            version=CONFIG_ENTRY_VERSION,
            data={},
            options=_build_options({}),
        )
        entry.add_to_hass(reauth_hass)
        assert await reauth_hass.config_entries.async_setup(entry.entry_id)
        await reauth_hass.async_block_till_done()
        assert cloud.journal == []
        flows = reauth_hass.config_entries.flow.async_progress()
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        caplog.clear()

        result = await reauth_hass.config_entries.flow.async_configure(
            flows[0]["flow_id"], {"accept_contract": True}
        )
        await reauth_hass.async_block_till_done()

        assert result["reason"] == "reauth_successful"
        assert entry.data[CONF_CONTRACT_ACCEPTED] is True
        assert entry.data[CONF_CONTRACT_VERSION] == CONTRACT_VERSION
        assert CONF_CONTRACT_ACCEPTED_AT in entry.data
        assert entry.state is ConfigEntryState.LOADED
        assert _setups(caplog) == 1
        assert cloud.signups == 1
        assert cloud.requests("rpc/register_instance") == 1
        health = reauth_hass.states.get(CLOUD_HEALTH_ID)
        assert health is not None
        assert health.attributes["identity"] == "ok"
        assert health.attributes["instance_id"] == INSTANCE_ID
        assert not [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR or "already been setup" in r.getMessage()
        ]
        # A single rule engine started by the acceptance (three ran side by
        # side in the field, each from its own setup)
        assert _count(caplog, "Rule engine initialized") == 1
        assert _count(caplog, "Unable to remove unknown service") == 0
        await _unload_all(reauth_hass)

    async def test_options_change_reloads_once(self, reauth_hass, cloud, caplog):
        """The options flow still reloads the entry, once, through the manager."""
        caplog.set_level(logging.INFO)
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=HA_UUID,
            version=CONFIG_ENTRY_VERSION,
            data={
                CONF_CONTRACT_ACCEPTED: True,
                CONF_CONTRACT_VERSION: CONTRACT_VERSION,
                CONF_CONTRACT_ACCEPTED_AT: "2026-12-01T09:00:00+00:00",
            },
            options=_build_options({}),
        )
        entry.add_to_hass(reauth_hass)
        assert await reauth_hass.config_entries.async_setup(entry.entry_id)
        await reauth_hass.async_block_till_done()
        caplog.clear()

        result = await reauth_hass.config_entries.options.async_init(entry.entry_id)
        result = await reauth_hass.config_entries.options.async_configure(
            result["flow_id"], {**entry.options, "inactive_timeout": 120}
        )
        await reauth_hass.async_block_till_done()

        assert entry.options["inactive_timeout"] == 120
        assert entry.state is ConfigEntryState.LOADED
        assert _setups(caplog) == 1
        assert cloud.signups == 1
        assert cloud.requests("rpc/register_instance") == 1
        assert _count(caplog, "Unable to remove unknown service") == 0
        assert reauth_hass.services.has_service(DOMAIN, "sync_now")
        await _unload_all(reauth_hass)

    async def test_category_change_alone_does_not_reload(
        self, reauth_hass, cloud, caplog
    ):
        """Unticking a data category in the options reloads nothing (TK-996)."""
        caplog.set_level(logging.INFO)
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=HA_UUID,
            version=CONFIG_ENTRY_VERSION,
            data={
                CONF_CONTRACT_ACCEPTED: True,
                CONF_CONTRACT_VERSION: CONTRACT_VERSION,
                CONF_CONTRACT_ACCEPTED_AT: "2026-12-01T09:00:00+00:00",
            },
            options=_build_options({}),
        )
        entry.add_to_hass(reauth_hass)
        assert await reauth_hass.config_entries.async_setup(entry.entry_id)
        await reauth_hass.async_block_till_done()
        caplog.clear()

        result = await reauth_hass.config_entries.options.async_init(entry.entry_id)
        result = await reauth_hass.config_entries.options.async_configure(
            result["flow_id"], {**entry.options, "consent_manual_actions": False}
        )
        await reauth_hass.async_block_till_done()

        assert entry.data[CONF_CONSENT_CATEGORIES]["manual_actions"] is False
        assert entry.state is ConfigEntryState.LOADED
        assert _setups(caplog) == 0
        assert _count(caplog, "Reloading Linus Brain integration") == 0
        assert _count(caplog, "applied without reload") == 1
        await _unload_all(reauth_hass)


class TestConcurrentIdentity:
    """Two coordinators of one installation asking for an identity at once."""

    @pytest.mark.parametrize(
        ("stored_owner", "cloud_owner", "expected"),
        [
            # Fresh installation: the first signs up and registers, the
            # second adopts the identity it saved
            (None, None, {"signup": 1, "rpc/register_instance": 1}),
            # Local identity the cloud still attaches to this home: both
            # check it, nothing is created
            ("anon-local", "anon-local", {"signup": 0, "rpc/register_instance": 0}),
            # Local identity the cloud attaches to another user: the first
            # reclaims it with the secret, the second finds it attached
            (
                "anon-local",
                "anon-other",
                {
                    "signup": 0,
                    "rpc/register_instance": 0,
                    "rpc/reclaim_instance": 1,
                },
            ),
        ],
        ids=["no-local-identity", "local-matches-cloud", "local-differs-from-cloud"],
    )
    async def test_concurrent_requests_share_one_identity(
        self, reauth_hass, cloud, stored_owner, cloud_owner, expected
    ):
        """Neither is refused, both get the same instance, nothing created twice."""
        coordinator_module = _integration_module("coordinator")
        store_module = _integration_module("utils.instance_store")
        if stored_owner is not None:
            store = store_module.InstanceStore(reauth_hass)
            assert await store.async_save(INSTANCE_ID, HA_UUID, "secret-local")
            assert await store.async_save_session(
                {
                    "access_token": f"access-{stored_owner}",
                    "refresh_token": f"refresh-{stored_owner}",
                    "expires_at": dt_util.utcnow().timestamp() + 3600,
                    "user_id": stored_owner,
                }
            )
        cloud.owner = cloud_owner
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=HA_UUID,
            version=CONFIG_ENTRY_VERSION,
            data={CONF_CONTRACT_ACCEPTED: True},
        )
        entry.add_to_hass(reauth_hass)
        first, second = (
            coordinator_module.LinusBrainCoordinator(
                hass=reauth_hass, config_entry=entry, cloud_enabled=True
            )
            for _ in range(2)
        )

        ids = await asyncio.gather(
            first.get_or_create_instance_id(), second.get_or_create_instance_id()
        )

        assert ids == [INSTANCE_ID, INSTANCE_ID]
        assert first.identity_state == "ok"
        assert second.identity_state == "ok"
        assert cloud.signups == expected["signup"]
        for path in ("rpc/register_instance", "rpc/reclaim_instance"):
            assert cloud.requests(path) == expected.get(path, 0), path
        expected_owner = "anon-1" if stored_owner is None else stored_owner
        assert cloud.owner == expected_owner
