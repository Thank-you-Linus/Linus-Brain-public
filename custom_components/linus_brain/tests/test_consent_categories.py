"""
Tests of the consent per data category (TK-996).

The trust contract is accepted once; each refusable data category
(const.CONSENT_CATEGORIES_REFUSABLE) is then accepted or refused on its own.
These tests go through the real SupabaseClient on a fake session (FakeCloud of
test_degraded_mode.py) and the real config entry setup:

- A refused category sends nothing on any of its routes: no light action
  (capture or replay), nothing buffered, no sign of life touched by the
  capture
- Unticking a category in the options stops its sending without reloading
  Linus Brain, and empties the buffer of light actions; its withdrawal mark,
  persisted with the entry, keeps an action buffered before it from leaving
  even when that purge could not be saved and Home Assistant restarted
- The manual adjustment of a light already on (TK-991, timer-driven) follows
  the same refusal: refused, or unticked during its window, nothing leaves
- A category added later (energy, for instance) starts unticked, on a new
  install and on an entry consented before it, and sends nothing until the
  home ticks it
- A home refusing every refusable category keeps the integration and its
  local lighting
- Static guard: the closed list of the client's write routes, each with its
  category; a new write route without a classification fails the test
"""

import ast
import asyncio
import inspect
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from .. import const as const_module
from ..config_flow import _build_options
from ..const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONSENT_WITHDRAWN_AT,
    CONF_CONTRACT_ACCEPTED,
    CONFIG_ENTRY_MINOR_VERSION,
    CONSENT_CATEGORIES_REFUSABLE,
    CONSENT_MANUAL_ACTIONS,
    DOMAIN,
    LIGHT_ADJUSTMENT_WINDOW_SECONDS,
)
from ..utils import consent as consent_module
from ..utils import supabase_client as supabase_client_module
from ..utils.consent import (
    category_accepted,
    category_withdrawn_at,
    with_withdrawals,
)
from . import test_degraded_mode as dm

degraded_hass = dm.degraded_hass
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors

BETA_ACCEPTED = {"manual_actions": True}
ENERGY = "energy"
DOMAIN_LOGGER = "custom_components.linus_brain"
BUFFER_LOGGER = f"{DOMAIN_LOGGER}.utils.light_action_buffer"
ENERGY_PATH = "energy_readings"

# Every method of SupabaseClient that writes (POST / PATCH, the /auth/v1 POSTs
# included), with the data category it carries: None = needed by the cloud
# service (identity, sign of life, connection, reads sent as a POST). A new
# write route must be added here with its category, or this test fails.
WRITE_ROUTES: dict[str, str | None] = {
    "async_signup": None,
    "_async_refresh_locked": None,
    "_identity_rpc": None,
    "register_instance": None,
    "reclaim_instance": None,
    "update_instance_last_seen": None,
    "send_light_action": CONSENT_MANUAL_ACTIONS,
    "push_rules_for_instance": "local_rules",
    # rpc/get_latest_app_version: a read sent as a POST
    "fetch_app_with_actions": None,
}
_WRITE_HELPERS = ("_http_post", "_http_patch", "_identity_rpc")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def cloud(fake_cloud: dm.FakeCloud):
    """The fake cloud, served for the whole test (setup and any reload)."""
    with patch.object(
        dm._integration_module("utils.supabase_client"),
        "async_get_clientsession",
        return_value=fake_cloud,
    ):
        yield fake_cloud


@pytest.fixture
async def unload_after(degraded_hass: HomeAssistant):
    """Unload every loaded entry at the end of the test (timers, listeners)."""
    yield
    for entry in degraded_hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await degraded_hass.config_entries.async_unload(entry.entry_id)
    await degraded_hass.async_block_till_done()


def _register(
    hass: HomeAssistant, categories: dict[str, bool] | None
) -> config_entries.ConfigEntry:
    """
    Register an entry with an accepted contract and the default options.

    Args:
        categories: Categories of a 2.2 entry, or None for an entry consented
            before TK-996 (2.1: one box for the whole contract)
    """
    entry = dm._register_entry(hass)
    if categories is None:
        hass.config_entries.async_update_entry(entry, options=_build_options({}))
    else:
        hass.config_entries.async_update_entry(
            entry,
            data={CONF_CONTRACT_ACCEPTED: True, CONF_CONSENT_CATEGORIES: categories},
            options=_build_options({}),
            minor_version=CONFIG_ENTRY_MINOR_VERSION,
        )
    return entry


async def _setup(hass: HomeAssistant, entry: Any, cloud: dm.FakeCloud) -> dict:
    """Set the entry up against the fake cloud; return its runtime objects."""
    cloud.mode = "ok"
    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return dm._entry_data(hass, entry)


def _calls(cloud: dm.FakeCloud, verb: str, path: str) -> int:
    """Number of requests of the journal to verb + REST path."""
    return sum(1 for e in cloud.journal if e["verb"] == verb and e["path"] == path)


def _next_day(freezer: Any) -> None:
    """
    Move the clock to the next day, whose sign of life is not sent yet.

    Without it, "the capture sends no sign of life" would hold for any capture:
    the setup already sent the one of the day (TK-995).
    """
    freezer.tick(timedelta(days=1))


def _defaults(result: dict) -> dict[str, Any]:
    """The default value of each field of a form."""
    return {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(getattr(key, "default", None))
    }


async def _submit_options(hass: HomeAssistant, entry: Any, user_input: dict):
    """Open the options flow and submit it (missing fields keep their default)."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    return result


def _reload_spy(hass: HomeAssistant):
    """Spy on the reload of a config entry."""
    return patch.object(
        hass.config_entries,
        "async_schedule_reload",
        wraps=hass.config_entries.async_schedule_reload,
    )


# ---------------------------------------------------------------------------
# The single reader
# ---------------------------------------------------------------------------


class TestCategoryAccepted:
    """utils.consent.category_accepted: fail closed."""

    @staticmethod
    def _entry(data: dict[str, Any]) -> MagicMock:
        entry = MagicMock()
        entry.data = data
        return entry

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            (
                {CONF_CONTRACT_ACCEPTED: True, CONF_CONSENT_CATEGORIES: BETA_ACCEPTED},
                True,
            ),
            (
                {CONF_CONTRACT_ACCEPTED: False, CONF_CONSENT_CATEGORIES: BETA_ACCEPTED},
                False,
            ),
            ({CONF_CONSENT_CATEGORIES: BETA_ACCEPTED}, False),
            ({CONF_CONTRACT_ACCEPTED: True, CONF_CONSENT_CATEGORIES: {}}, False),
            ({CONF_CONTRACT_ACCEPTED: True}, False),
            (
                {
                    CONF_CONTRACT_ACCEPTED: True,
                    CONF_CONSENT_CATEGORIES: {"manual_actions": False},
                },
                False,
            ),
            (
                {
                    CONF_CONTRACT_ACCEPTED: True,
                    CONF_CONSENT_CATEGORIES: {"manual_actions": "yes"},
                },
                False,
            ),
            (
                {CONF_CONTRACT_ACCEPTED: True, CONF_CONSENT_CATEGORIES: ["x"]},
                False,
            ),
        ],
        ids=[
            "accepted",
            "contract_refused",
            "contract_absent",
            "empty",
            "categories_absent",
            "refused",
            "not_true",
            "malformed",
        ],
    )
    def test_manual_actions(self, data, expected):
        assert category_accepted(self._entry(data), CONSENT_MANUAL_ACTIONS) is expected

    def test_category_outside_the_registry_is_refused(self):
        entry = self._entry(
            {
                CONF_CONTRACT_ACCEPTED: True,
                CONF_CONSENT_CATEGORIES: {"local_rules": True},
            }
        )
        assert category_accepted(entry, "local_rules") is False

    def test_no_entry_is_refused(self):
        assert category_accepted(None, CONSENT_MANUAL_ACTIONS) is False


class TestWithdrawalMark:
    """with_withdrawals / category_withdrawn_at: the durable withdrawal mark."""

    NOW = "2026-12-24T18:00:00+00:00"

    @staticmethod
    def _entry(data: dict[str, Any]) -> MagicMock:
        entry = MagicMock()
        entry.data = data
        return entry

    def _updated(self, data: dict[str, Any], categories: dict[str, Any]) -> dict:
        with patch.object(
            consent_module.dt_util,
            "utcnow",
            return_value=consent_module.dt_util.parse_datetime(self.NOW),
        ):
            return with_withdrawals(data, categories)

    def test_withdrawal_stamps_the_category(self):
        data = {CONF_CONTRACT_ACCEPTED: True, CONF_CONSENT_CATEGORIES: BETA_ACCEPTED}

        updated = self._updated(data, {"manual_actions": False})

        assert updated[CONF_CONSENT_CATEGORIES] == {"manual_actions": False}
        assert updated[CONF_CONSENT_WITHDRAWN_AT] == {"manual_actions": self.NOW}
        assert updated[CONF_CONTRACT_ACCEPTED] is True
        assert CONF_CONSENT_WITHDRAWN_AT not in data

    @pytest.mark.parametrize(
        ("previous", "categories"),
        [
            ({"manual_actions": False}, {"manual_actions": False}),
            ({"manual_actions": False}, {"manual_actions": True}),
            ({}, {"manual_actions": False}),
            (BETA_ACCEPTED, BETA_ACCEPTED),
        ],
        ids=["still_refused", "accepted_again", "never_accepted", "still_accepted"],
    )
    def test_no_withdrawal_no_mark(self, previous, categories):
        data = {CONF_CONSENT_CATEGORIES: previous}

        assert CONF_CONSENT_WITHDRAWN_AT not in self._updated(data, categories)

    def test_earlier_mark_is_kept_when_accepted_again(self):
        earlier = {"manual_actions": "2026-12-01T00:00:00+00:00"}
        data = {
            CONF_CONSENT_CATEGORIES: {"manual_actions": False},
            CONF_CONSENT_WITHDRAWN_AT: earlier,
        }

        updated = self._updated(data, {"manual_actions": True})

        assert updated[CONF_CONSENT_WITHDRAWN_AT] == earlier

    def test_withdrawn_at_reads_the_mark(self):
        entry = self._entry({CONF_CONSENT_WITHDRAWN_AT: {"manual_actions": self.NOW}})

        assert category_withdrawn_at(entry, CONSENT_MANUAL_ACTIONS) == (
            consent_module.dt_util.parse_datetime(self.NOW)
        )

    @pytest.mark.parametrize(
        "data",
        [{}, {CONF_CONSENT_WITHDRAWN_AT: ["x"]}, {CONF_CONSENT_WITHDRAWN_AT: {}}],
        ids=["absent", "malformed", "other_category"],
    )
    def test_never_withdrawn(self, data):
        assert category_withdrawn_at(self._entry(data), CONSENT_MANUAL_ACTIONS) is None
        assert category_withdrawn_at(None, CONSENT_MANUAL_ACTIONS) is None

    @pytest.mark.parametrize(
        "value", [None, "not a date", "2026-12-24T18:00:00"], ids=str
    )
    def test_unreadable_mark_fails_closed(self, value):
        """A mark present but unreadable is now: nothing buffered may leave."""
        entry = self._entry({CONF_CONSENT_WITHDRAWN_AT: {"manual_actions": value}})
        before = consent_module.dt_util.utcnow()

        withdrawn_at = category_withdrawn_at(entry, CONSENT_MANUAL_ACTIONS)

        assert withdrawn_at is not None
        assert withdrawn_at >= before


# ---------------------------------------------------------------------------
# A refused category sends nothing, on each of its routes
# ---------------------------------------------------------------------------


class TestRefusedManualActions:
    """manual_actions refused: no light action leaves, by capture or replay."""

    async def test_capture_sends_and_buffers_nothing_nor_touches_last_seen(
        self,
        degraded_hass,
        cloud,
        freezer,
        unload_after,
        hass_storage,
        assert_no_unexpected_errors,
    ):
        entry = _register(degraded_hass, {"manual_actions": False})
        data = await _setup(degraded_hass, entry, cloud)
        _next_day(freezer)
        cloud.journal.clear()

        await dm._manual_light_action(degraded_hass, data["light_learning"])

        assert _calls(cloud, "POST", "light_actions") == 0
        assert _calls(cloud, "PATCH", "ha_instances") == 0
        assert cloud.received_light_actions == []
        assert data["light_learning"].get_pending_count() == 0
        stored = hass_storage.get("linus_brain.light_actions")
        assert stored is None or stored["data"]["entries"] == []
        assert_no_unexpected_errors()

    async def test_replay_sends_nothing_and_empties_the_buffer(
        self, degraded_hass, cloud, unload_after, assert_no_unexpected_errors
    ):
        entry = _register(degraded_hass, {"manual_actions": False})
        data = await _setup(degraded_hass, entry, cloud)
        buffer = data["coordinator"].light_action_buffer
        await buffer.async_enqueue({"context_id": "ctx-old", "entity_id": dm.LIGHT_ID})
        cloud.journal.clear()

        assert await data["light_learning"].async_replay_pending_actions() is True
        client = data["coordinator"].supabase_client
        assert await client.send_light_action({"entity_id": dm.LIGHT_ID}) is False

        assert buffer.get_pending_count() == 0
        assert _calls(cloud, "POST", "light_actions") == 0
        assert cloud.received_light_actions == []
        assert_no_unexpected_errors()

    async def test_setup_drops_the_actions_buffered_before_the_refusal(
        self,
        degraded_hass,
        cloud,
        unload_after,
        hass_storage,
        assert_no_unexpected_errors,
    ):
        hass_storage["linus_brain.light_actions"] = {
            "version": 1,
            "minor_version": 1,
            "key": "linus_brain.light_actions",
            "data": {
                "version": 1,
                "entries": [
                    {
                        "id": "ctx-old",
                        "payload": {"context_id": "ctx-old", "entity_id": dm.LIGHT_ID},
                        "attempts": 0,
                        "queued_at": "2026-12-01T00:00:00+00:00",
                    }
                ],
            },
        }
        entry = _register(degraded_hass, {"manual_actions": False})

        data = await _setup(degraded_hass, entry, cloud)

        assert data["coordinator"].light_action_buffer.get_pending_count() == 0
        assert _calls(cloud, "POST", "light_actions") == 0
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# Unticking in the options: applied at once, without any reload
# ---------------------------------------------------------------------------


class TestOptionsWithoutReload:
    """A change of the categories alone reloads nothing."""

    async def test_unticking_manual_actions_stops_it_and_empties_the_buffer(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        coordinator = data["coordinator"]
        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        await coordinator.light_action_buffer.async_enqueue(
            {"context_id": "ctx-old", "entity_id": dm.LIGHT_ID}
        )
        options = dict(entry.options)
        _next_day(freezer)
        cloud.journal.clear()

        with _reload_spy(degraded_hass) as reload:
            result = await _submit_options(
                degraded_hass, entry, {"consent_manual_actions": False}
            )
        await dm._manual_light_action(degraded_hass, data["light_learning"])

        assert result["type"] == "create_entry"
        reload.assert_not_called()
        assert entry.state is ConfigEntryState.LOADED
        assert dm._entry_data(degraded_hass, entry)["coordinator"] is coordinator
        assert entry.data[CONF_CONSENT_CATEGORIES] == {"manual_actions": False}
        assert entry.options == options
        assert coordinator.light_action_buffer.get_pending_count() == 0
        assert _calls(cloud, "POST", "light_actions") == 0
        assert _calls(cloud, "PATCH", "ha_instances") == 0
        assert_no_unexpected_errors()

    async def test_refusal_during_a_send_never_buffers_it_after_the_purge(
        self, degraded_hass, cloud, unload_after, assert_no_unexpected_errors
    ):
        """
        The send loses the race with an options refusal: nothing buffered.

        The capture passes its consent check, its send is paused, the home
        unticks manual_actions and the purge ends, then the send resumes: the
        client refuses it (live entry) and the action must not be buffered
        after the purge, so no later replay can send it.
        """
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        coordinator = data["coordinator"]
        client = coordinator.supabase_client
        buffer = coordinator.light_action_buffer
        send_entered = asyncio.Event()
        release_send = asyncio.Event()
        purged = asyncio.Event()
        real_send = client.send_light_action
        real_purge = buffer.async_purge

        async def paused_send(payload: dict[str, Any]) -> bool:
            send_entered.set()
            await release_send.wait()
            return await real_send(payload)

        async def spied_purge() -> int:
            dropped = await real_purge()
            purged.set()
            return dropped

        cloud.journal.clear()
        with (
            patch.object(client, "send_light_action", paused_send),
            patch.object(buffer, "async_purge", spied_purge),
            _reload_spy(degraded_hass) as reload,
        ):
            degraded_hass.states.async_set(
                dm.LIGHT_ID, "on", context=dm.Context(user_id=dm.USER_ID)
            )
            await asyncio.wait_for(send_entered.wait(), 5)

            form = await degraded_hass.config_entries.options.async_init(entry.entry_id)
            await degraded_hass.config_entries.options.async_configure(
                form["flow_id"], {"consent_manual_actions": False}
            )
            await asyncio.wait_for(purged.wait(), 5)

            release_send.set()
            await degraded_hass.async_block_till_done()

        reload.assert_not_called()
        assert buffer.get_pending_count() == 0
        assert _calls(cloud, "POST", "light_actions") == 0

        # Consent given back: the replay finds nothing of that action
        form = await degraded_hass.config_entries.options.async_init(entry.entry_id)
        await degraded_hass.config_entries.options.async_configure(
            form["flow_id"], {"consent_manual_actions": True}
        )
        await degraded_hass.async_block_till_done()
        assert await data["light_learning"].async_replay_pending_actions() is True
        assert _calls(cloud, "POST", "light_actions") == 0
        assert cloud.received_light_actions == []
        assert_no_unexpected_errors()

    async def test_unsaved_purge_never_replays_after_a_restart(
        self, degraded_hass, cloud, unload_after, hass_storage, freezer, caplog
    ):
        """
        The purge cannot write the store: its payloads never leave anyway.

        The home unticks manual_actions while the store of the buffer fails,
        so the old payload stays in storage. The home ticks the box again and
        Home Assistant restarts from that unchanged store: the withdrawal mark,
        persisted with the entry, keeps the payload from being replayed.
        """
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        buffer = data["coordinator"].light_action_buffer
        await buffer.async_enqueue({"context_id": "ctx-old", "entity_id": dm.LIGHT_ID})
        stored = hass_storage["linus_brain.light_actions"]["data"]["entries"]
        assert [e["id"] for e in stored] == ["ctx-old"]
        freezer.tick(timedelta(seconds=1))

        with (
            patch.object(buffer._store, "async_save", side_effect=OSError("disk")),
            _reload_spy(degraded_hass) as reload,
        ):
            await _submit_options(
                degraded_hass, entry, {"consent_manual_actions": False}
            )
            assert buffer.get_pending_count() == 0
            await _submit_options(
                degraded_hass, entry, {"consent_manual_actions": True}
            )

        reload.assert_not_called()
        stored = hass_storage["linus_brain.light_actions"]["data"]["entries"]
        assert [e["id"] for e in stored] == ["ctx-old"]
        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        assert CONSENT_MANUAL_ACTIONS in entry.data[CONF_CONSENT_WITHDRAWN_AT]

        # Restart from the unchanged store, consent given back
        assert await degraded_hass.config_entries.async_unload(entry.entry_id)
        await degraded_hass.async_block_till_done()
        cloud.journal.clear()
        data = await _setup(degraded_hass, entry, cloud)

        assert data["coordinator"].light_action_buffer.get_pending_count() == 0
        assert await data["light_learning"].async_replay_pending_actions() is True
        assert _calls(cloud, "POST", "light_actions") == 0
        assert cloud.received_light_actions == []
        assert hass_storage["linus_brain.light_actions"]["data"]["entries"] == []
        # The only errors: the store that could not be written, said as such
        errors = [
            (r.name, r.getMessage())
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith(DOMAIN_LOGGER)
        ]
        assert errors == [
            (BUFFER_LOGGER, "Failed to save pending light actions: disk"),
            (
                BUFFER_LOGGER,
                "Dropped 1 pending light actions from memory only: storage could "
                "not be written; they will never be sent",
            ),
        ]

    async def test_action_queued_after_the_consent_came_back_is_replayed(
        self, degraded_hass, cloud, unload_after, freezer, assert_no_unexpected_errors
    ):
        """Control: the mark drops only what was queued before it."""
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        await _submit_options(degraded_hass, entry, {"consent_manual_actions": False})
        await _submit_options(degraded_hass, entry, {"consent_manual_actions": True})
        freezer.tick(timedelta(seconds=1))
        buffer = data["coordinator"].light_action_buffer
        await buffer.async_enqueue({"context_id": "ctx-new", "entity_id": dm.LIGHT_ID})
        cloud.journal.clear()

        assert await data["light_learning"].async_replay_pending_actions() is True

        assert _calls(cloud, "POST", "light_actions") == 1
        assert_no_unexpected_errors()


class TestAdjustmentRoute:
    """
    The manual adjustment of a light already on (TK-991) obeys the refusal.

    Its capture is driven by a window timer: these tests go through the real
    event bus and the real timer, only the frozen clock moves.
    """

    @staticmethod
    def _adjust(hass: HomeAssistant, brightness: int) -> None:
        hass.states.async_set(
            dm.LIGHT_ID,
            "on",
            {"brightness": brightness},
            context=Context(user_id=dm.USER_ID),
        )

    async def test_refused_category_sends_nothing_after_the_window(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        degraded_hass.states.async_set(dm.LIGHT_ID, "on", {"brightness": 100})
        entry = _register(degraded_hass, {"manual_actions": False})
        data = await _setup(degraded_hass, entry, cloud)
        _next_day(freezer)
        cloud.journal.clear()

        self._adjust(degraded_hass, 200)
        await dm._advance(degraded_hass, freezer, LIGHT_ADJUSTMENT_WINDOW_SECONDS + 1)

        assert _calls(cloud, "POST", "light_actions") == 0
        assert _calls(cloud, "PATCH", "ha_instances") == 0
        assert data["light_learning"].get_pending_count() == 0
        assert_no_unexpected_errors()

    async def test_unticked_during_the_window_sends_nothing_without_reload(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        degraded_hass.states.async_set(dm.LIGHT_ID, "on", {"brightness": 100})
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        _next_day(freezer)
        cloud.journal.clear()

        self._adjust(degraded_hass, 200)
        await degraded_hass.async_block_till_done()
        assert dm.LIGHT_ID in data["light_learning"]._adjustments
        with _reload_spy(degraded_hass) as reload:
            await _submit_options(
                degraded_hass, entry, {"consent_manual_actions": False}
            )
        await dm._advance(degraded_hass, freezer, LIGHT_ADJUSTMENT_WINDOW_SECONDS + 1)

        reload.assert_not_called()
        assert _calls(cloud, "POST", "light_actions") == 0
        assert _calls(cloud, "PATCH", "ha_instances") == 0
        assert data["light_learning"].get_pending_count() == 0
        assert_no_unexpected_errors()

    async def test_accepted_category_sends_the_adjustment(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        """Control: the same gesture, category accepted, leaves once."""
        degraded_hass.states.async_set(dm.LIGHT_ID, "on", {"brightness": 100})
        entry = _register(degraded_hass, {"manual_actions": True})
        await _setup(degraded_hass, entry, cloud)
        cloud.journal.clear()

        self._adjust(degraded_hass, 200)
        await dm._advance(degraded_hass, freezer, LIGHT_ADJUSTMENT_WINDOW_SECONDS + 1)

        assert _calls(cloud, "POST", "light_actions") == 1
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# A category added later starts unticked
# ---------------------------------------------------------------------------


@pytest.fixture
def energy_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry with a future category, energy (both module objects)."""
    registry = (*CONSENT_CATEGORIES_REFUSABLE, ENERGY)
    for module in (const_module, dm._integration_module("const")):
        monkeypatch.setattr(module, "CONSENT_CATEGORIES_REFUSABLE", registry)


class TestFutureCategory:
    """energy, added after the install: unticked, refused until accepted."""

    async def test_install_form_shows_it_unticked(self, degraded_hass, energy_registry):
        result = await degraded_hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )

        defaults = _defaults(result)
        assert defaults["consent_energy"] is False
        assert defaults["consent_manual_actions"] is False

    async def test_beta_entry_gets_it_unticked_and_sends_nothing_until_accepted(
        self,
        degraded_hass,
        cloud,
        unload_after,
        energy_registry,
        assert_no_unexpected_errors,
    ):
        entry = _register(degraded_hass, None)
        data = await _setup(degraded_hass, entry, cloud)
        client = data["coordinator"].supabase_client
        url = f"{client.rest_url}/{ENERGY_PATH}"

        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        assert client.category_allowed(ENERGY) is False
        status, _ = await client._http_post(url, {}, category=ENERGY)
        assert status == supabase_client_module.STATUS_UNAVAILABLE
        assert _calls(cloud, "POST", ENERGY_PATH) == 0

        form = await degraded_hass.config_entries.options.async_init(entry.entry_id)
        defaults = _defaults(form)
        assert defaults["consent_energy"] is False
        assert defaults["consent_manual_actions"] is True

        with _reload_spy(degraded_hass) as reload:
            await degraded_hass.config_entries.options.async_configure(
                form["flow_id"], {"consent_energy": True}
            )
            await degraded_hass.async_block_till_done()

        reload.assert_not_called()
        assert client.category_allowed(ENERGY) is True
        status, _ = await client._http_post(url, {}, category=ENERGY)
        assert status == 200
        assert _calls(cloud, "POST", ENERGY_PATH) == 1
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# Refusing everything keeps the integration and its local lighting
# ---------------------------------------------------------------------------


class TestRefuseEverything:
    async def test_setup_and_local_lighting_survive(
        self, degraded_hass, cloud, unload_after, assert_no_unexpected_errors
    ):
        entry = _register(degraded_hass, {"manual_actions": False})
        await _setup(degraded_hass, entry, cloud)
        turn_on = async_mock_service(degraded_hass, "light", "turn_on")
        async_mock_service(degraded_hass, "light", "turn_off")
        await dm._turn_feature(degraded_hass, True)
        turn_on.clear()

        degraded_hass.states.async_set(dm.MOTION_ID, "on", {"device_class": "motion"})
        await degraded_hass.async_block_till_done()

        assert turn_on, "light.turn_on was never called"
        assert dm.LIGHT_ID in turn_on[0].data["entity_id"]
        assert _calls(cloud, "POST", "light_actions") == 0
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# Static guard: the closed list of the write routes
# ---------------------------------------------------------------------------


def _write_routes() -> dict[str, list[str | None]]:
    """
    Every method of SupabaseClient that writes, with the categories it passes.

    A write is a call to _http_post, _http_patch or _identity_rpc, or to
    _auth_request with "post". The category is the `category=` keyword of the
    call, resolved from the module's constants; None when absent.
    """
    tree = ast.parse(inspect.getsource(supabase_client_module))
    client = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SupabaseClient"
    )
    routes: dict[str, list[str | None]] = {}
    for method in client.body:
        if not isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(method):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
            ):
                continue
            name = node.func.attr
            is_auth_post = (
                name == "_auth_request"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "post"
            )
            if name not in _WRITE_HELPERS and not is_auth_post:
                continue
            category = next(
                (kw.value for kw in node.keywords if kw.arg == "category"), None
            )
            if isinstance(category, ast.Name):
                value = getattr(supabase_client_module, category.id)
            elif isinstance(category, ast.Constant):
                value = category.value
            else:
                value = None
            routes.setdefault(method.name, []).append(value)
    return routes


class TestWriteRoutes:
    """Every write route of the client is classified, none is forgotten."""

    def test_the_list_of_write_routes_is_closed(self):
        assert set(_write_routes()) == set(WRITE_ROUTES)

    def test_each_route_carries_its_category(self):
        for method, categories in _write_routes().items():
            assert categories == [WRITE_ROUTES[method]] * len(categories), method

    def test_refusable_routes_use_the_registry_and_local_rules_is_outside(self):
        categories = {c for c in WRITE_ROUTES.values() if c is not None}
        assert categories - set(CONSENT_CATEGORIES_REFUSABLE) == {"local_rules"}
        assert supabase_client_module.LOCAL_RULES_CATEGORY == "local_rules"
