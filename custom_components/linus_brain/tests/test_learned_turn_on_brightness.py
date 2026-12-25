"""
Turn-on brightness learned per area from the manual adjustments — TK-994.

Key responsibilities:
- The read (SupabaseClient.fetch_learned_turn_on_brightness) on the real
  client over a fake HTTP session: 200 -> {area: pct} (unusable rows dropped),
  [] -> {}, 404 (migration absent) -> None without warning, timeout and 503 ->
  None without ERROR
- End to end on the real integration and the real event bus (fixtures of
  test_degraded_mode.py): for each trigger (setup, the hourly read, the Sync
  button, the cloud recovery) the fake cloud changes its answer and the test
  reads hass.states of number.linus_brain_default_brightness_<area>: state,
  turn_on_brightness_source and learned_turn_on_brightness
- Offline (timeout, 503): the last learned value stays applied and "learned",
  else the household's value, else 100 %; without consent, no call at all
- Recovery order: the read comes after the replay of the buffered actions; a
  failed replay means no read; a read giving None keeps the last value and
  the pass still succeeds
- A removed entity is no longer subscribed: no state is written for it
"""

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CONTRACT_ACCEPTED,
    DOMAIN,
    LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS,
    RECOVERY_PROBE_INTERVAL,
)
from ..utils import supabase_client as supabase_client_module
from ..utils.supabase_client import SupabaseClient
from . import test_degraded_mode as dm

NUMBER_ID = f"number.linus_brain_default_brightness_{dm.AREA_ID}"
LEARNED_PATH = "rpc/learned_turn_on_brightness"

degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
assert_no_unexpected_errors = dm.assert_no_unexpected_errors


def _row(area_id: str, pct: Any, samples: int = 5, corrections: int = 0) -> dict:
    return {
        "area_id": area_id,
        "brightness_pct": pct,
        "samples": samples,
        "corrections": corrections,
    }


class LearningCloud(dm.FakeCloud):
    """The fake cloud of test_degraded_mode, with two knobs of TK-994.

    ``rows_after_replay``: once a light action reached the cloud, the learned
    rows become these (the cloud computes from the replayed adjustments).
    ``refuse_light_actions``: light action writes answer 503 (failed replay).
    """

    def __init__(self) -> None:
        super().__init__()
        self.rows_after_replay: list[dict[str, Any]] | None = None
        self.refuse_light_actions = False

    def _route(self, verb: str, path: str, body: Any) -> Any:
        if verb == "POST" and path == "light_actions" and self.refuse_light_actions:
            return dm._FakeResponse(503, text="Service Unavailable")
        if (
            path == LEARNED_PATH
            and self.rows_after_replay is not None
            and self.received_light_actions
        ):
            self.learned_rows = self.rows_after_replay
        return super()._route(verb, path, body)

    def learned_reads(self, since: int = 0) -> int:
        return sum(1 for e in self.journal[since:] if e["path"] == LEARNED_PATH)


@pytest.fixture
def fake_cloud() -> LearningCloud:
    """The database, healthy until a test says otherwise."""
    return LearningCloud()


def _number(hass: HomeAssistant) -> tuple[float, str, int | None]:
    state = hass.states.get(NUMBER_ID)
    assert state is not None, [s.entity_id for s in hass.states.async_all("number")]
    return (
        float(state.state),
        state.attributes["turn_on_brightness_source"],
        state.attributes["learned_turn_on_brightness"],
    )


# ---------------------------------------------------------------------------
# The read, on the real client over a fake session
# ---------------------------------------------------------------------------


@pytest.fixture
def client(hass, fake_cloud):
    """A real SupabaseClient holding a session, talking to the fake cloud."""
    with patch.object(
        supabase_client_module, "async_get_clientsession", return_value=fake_cloud
    ):
        real = SupabaseClient(MagicMock(), "https://demo.supabase.co", "key")
    real._session = {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": dt_util.utcnow().timestamp() + 10 * 86400,
        "user_id": "user-1",
    }
    return real


class TestTheRead:
    """fetch_learned_turn_on_brightness: dict, {} or None, never an error."""

    async def test_rows_become_a_dict_and_unusable_rows_are_dropped(
        self, client, fake_cloud
    ):
        fake_cloud.learned_rows = [
            _row("salon", 40),
            _row("cuisine", 100),
            _row("bureau", 0),
            _row("entree", 101),
            _row("", 50),
            {"area_id": "garage"},
            _row("cave", "abc"),
            _row("chambre", True),
        ]
        assert await client.fetch_learned_turn_on_brightness() == {
            "salon": 40,
            "cuisine": 100,
        }
        assert fake_cloud.journal[-1]["verb"] == "GET"
        assert fake_cloud.journal[-1]["path"] == LEARNED_PATH
        # No instance id is sent: the function reads the caller's rows only
        assert fake_cloud.journal[-1]["params"] == {}

    async def test_no_row_is_an_empty_dict(self, client, fake_cloud):
        result = await client.fetch_learned_turn_on_brightness()
        assert result == {}
        assert result is not None

    async def test_missing_migration_is_none_logged_at_debug(
        self, client, fake_cloud, caplog
    ):
        caplog.set_level("DEBUG", logger=dm.LOGGER_ROOT)
        fake_cloud.learned_status = 404
        assert await client.fetch_learned_turn_on_brightness() is None
        records = [
            r for r in caplog.records if "Learned turn-on brightness" in r.getMessage()
        ]
        assert records and all(r.levelname == "DEBUG" for r in records)

    @pytest.mark.parametrize("mode", dm.FAILURE_MODES)
    async def test_unreachable_cloud_is_none_without_error(
        self, client, fake_cloud, caplog, mode
    ):
        caplog.set_level("DEBUG", logger=dm.LOGGER_ROOT)
        fake_cloud.mode = mode
        assert await client.fetch_learned_turn_on_brightness() is None
        assert fake_cloud.journal[-1]["path"] == LEARNED_PATH
        assert [r for r in caplog.records if r.levelname == "ERROR"] == []


# ---------------------------------------------------------------------------
# End to end: the four triggers, read through hass.states
# ---------------------------------------------------------------------------


class TestTheTriggers:
    """Setup, hourly read, Sync button and recovery reach the entity."""

    async def test_setup_applies_the_learned_value(
        self, degraded_hass, setup_entry, fake_cloud, assert_no_unexpected_errors
    ):
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        assert _number(degraded_hass) == (40, "learned", 40)
        assert fake_cloud.learned_reads() == 1
        assert_no_unexpected_errors()

    async def test_setup_without_learned_value_is_100(
        self, degraded_hass, setup_entry, fake_cloud
    ):
        assert await setup_entry("ok") is True
        assert _number(degraded_hass) == (100, "default", None)

    async def test_the_household_value_always_wins(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        await hass.services.async_call(
            "number", "set_value", {"entity_id": NUMBER_ID, "value": 70}, blocking=True
        )
        assert _number(hass) == (70, "user", 40)
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 20)]
        learned = dm._entry_data(hass, config_entry)["learned_brightness"]
        assert await learned.async_refresh() is True
        await hass.async_block_till_done()
        assert _number(hass) == (70, "user", 20)
        area_manager = dm._entry_data(hass, config_entry)["area_manager"]
        assert area_manager.get_turn_on_brightness(dm.AREA_ID) == 70

    async def test_hourly_read_with_time_and_cloud_only(
        self, degraded_hass, setup_entry, fake_cloud, freezer
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        assert _number(hass) == (100, "default", None)

        fake_cloud.learned_rows = [_row(dm.AREA_ID, 60)]
        mark = len(fake_cloud.journal)
        await dm._advance(hass, freezer, LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS - 1)
        assert fake_cloud.learned_reads(mark) == 0
        assert _number(hass) == (100, "default", None)
        await dm._advance(hass, freezer, 1)
        assert fake_cloud.learned_reads(mark) == 1
        assert _number(hass) == (60, "learned", 60)

        # The cloud no longer returns the area: back to 100 % at the next hour
        fake_cloud.learned_rows = []
        await dm._advance(hass, freezer, LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS)
        assert _number(hass) == (100, "default", None)

    async def test_sync_button_reads_it_again(
        self, degraded_hass, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 55)]
        button_id = er.async_get(hass).async_get_entity_id(
            "button", DOMAIN, dm.SYNC_BUTTON_UNIQUE_ID
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )
        await hass.async_block_till_done()
        assert _number(hass) == (55, "learned", 55)

    @pytest.mark.parametrize("mode", dm.FAILURE_MODES)
    async def test_recovery_reads_after_the_replay(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        mode,
    ):
        """A buffered adjustment moves the median from 40 to 60 once replayed."""
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        assert _number(hass) == (40, "learned", 40)

        fake_cloud.mode = mode
        await dm._advance(hass, freezer, RECOVERY_PROBE_INTERVAL)
        data = dm._entry_data(hass, config_entry)
        await dm._manual_light_action(hass, data["light_learning"])
        assert data["light_learning"].get_pending_count() >= 1
        assert _number(hass) == (40, "learned", 40)

        fake_cloud.rows_after_replay = [_row(dm.AREA_ID, 60)]
        fake_cloud.mode = "ok"
        mark = len(fake_cloud.journal)
        await dm._advance_until(hass, freezer, lambda: _number(hass)[0] == 60)

        traffic = [e["path"] for e in fake_cloud.journal[mark:]]
        last_replay = max(i for i, p in enumerate(traffic) if p == "light_actions")
        first_read = traffic.index(LEARNED_PATH)
        assert last_replay < first_read
        assert _number(hass) == (60, "learned", 60)
        assert data["cloud_recovery"].get_status()["is_degraded"] is False
        assert_no_unexpected_errors()

    async def test_failed_replay_means_no_read(
        self, degraded_hass, config_entry, setup_entry, fake_cloud, freezer
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        fake_cloud.mode = "http_503"
        await dm._advance(hass, freezer, RECOVERY_PROBE_INTERVAL)
        data = dm._entry_data(hass, config_entry)
        await dm._manual_light_action(hass, data["light_learning"])

        fake_cloud.rows_after_replay = [_row(dm.AREA_ID, 60)]
        fake_cloud.refuse_light_actions = True
        fake_cloud.mode = "ok"
        mark = len(fake_cloud.journal)
        recovery = data["cloud_recovery"]
        # Only time and the cloud change: the probe runs the passes
        for _ in range(3):
            await dm._advance(hass, freezer, RECOVERY_PROBE_INTERVAL)
        assert recovery.get_status()["last_failed_step"] == "replay"
        assert data["light_learning"].get_pending_count() >= 1
        assert fake_cloud.learned_reads(mark) == 0
        assert _number(hass) == (40, "learned", 40)

    async def test_read_giving_none_keeps_the_value_and_the_pass_succeeds(
        self, degraded_hass, config_entry, setup_entry, fake_cloud, freezer
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        fake_cloud.mode = "http_503"
        await dm._advance(hass, freezer, RECOVERY_PROBE_INTERVAL)

        fake_cloud.learned_status = 404
        fake_cloud.mode = "ok"
        mark = len(fake_cloud.journal)
        recovery = dm._entry_data(hass, config_entry)["cloud_recovery"]
        assert await recovery.async_run_recovery() is True
        assert fake_cloud.learned_reads(mark) == 1
        assert recovery.get_status()["last_failed_step"] is None
        assert _number(hass) == (40, "learned", 40)


# ---------------------------------------------------------------------------
# Unavailable cloud, no consent, removed entity
# ---------------------------------------------------------------------------


class TestWithoutTheCloud:
    """The last learned value, else the household's, else 100 %."""

    async def test_missing_migration_keeps_the_last_value(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        fake_cloud.learned_status = 404
        learned = dm._entry_data(hass, config_entry)["learned_brightness"]
        assert await learned.async_refresh() is False
        assert _number(hass) == (40, "learned", 40)

    @pytest.mark.parametrize("mode", dm.FAILURE_MODES)
    async def test_last_value_then_household_then_100(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        mode,
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True

        fake_cloud.mode = mode
        await dm._advance(hass, freezer, LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS)
        assert _number(hass) == (40, "learned", 40)

        await hass.services.async_call(
            "number", "set_value", {"entity_id": NUMBER_ID, "value": 70}, blocking=True
        )
        assert _number(hass) == (70, "user", 40)
        assert_no_unexpected_errors()

    @pytest.mark.parametrize("mode", dm.FAILURE_MODES)
    async def test_no_cache_is_100(
        self, degraded_hass, setup_entry, fake_cloud, assert_no_unexpected_errors, mode
    ):
        assert await setup_entry(mode) is True
        assert _number(degraded_hass) == (100, "default", None)
        assert_no_unexpected_errors()

    async def test_no_consent_no_call(
        self, degraded_hass, config_entry, setup_entry, fake_cloud, freezer
    ):
        hass = degraded_hass
        hass.config_entries.async_update_entry(
            config_entry, data={CONF_CONTRACT_ACCEPTED: False}
        )
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        assert await setup_entry("ok") is True
        await dm._advance(hass, freezer, LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS)
        learned = dm._entry_data(hass, config_entry)["learned_brightness"]
        assert await learned.async_refresh() is False
        assert fake_cloud.learned_reads() == 0
        assert _number(hass) == (100, "default", None)


class TestRemovedEntity:
    """Negative case: the subscription goes with the entity."""

    async def test_no_state_written_after_removal(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        assert hass.states.get(NUMBER_ID) is not None
        er.async_get(hass).async_remove(NUMBER_ID)
        await hass.async_block_till_done()
        assert hass.states.get(NUMBER_ID) is None

        written: list[Any] = []
        hass.bus.async_listen(
            EVENT_STATE_CHANGED,
            lambda event: (
                written.append(event.data)
                if event.data["entity_id"] == NUMBER_ID
                else None
            ),
        )
        fake_cloud.learned_rows = [_row(dm.AREA_ID, 40)]
        learned = dm._entry_data(hass, config_entry)["learned_brightness"]
        assert await learned.async_refresh() is True
        await hass.async_block_till_done()
        assert written == []
        assert hass.states.get(NUMBER_ID) is None


def test_refresh_interval_is_one_hour():
    assert timedelta(seconds=LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS) == timedelta(
        hours=1
    )
