"""
Manual adjustments of a light already on, through the real event bus (TK-991).

A user dragging the brightness, color temperature or color of a light that
stays on produces state changes on -> on. Since TK-991 they go to the cloud as
one light action (category 2 of the epic), its final value, once
LIGHT_ADJUSTMENT_WINDOW_SECONDS have passed without a new value. These tests
drive the real integration setup, the real Home Assistant event bus and the
real timers (fixtures of test_degraded_mode.py): only the HTTP session is
faked and only the frozen clock moves.

Key responsibilities:
- A user adjustment of a light of an area produces one `light_actions` row of
  type brightness, color_temp or color, with the states before and after; the
  color temperature leaves in mireds whatever the light reports
- A slider dragged continuously is one send, its final value, after the
  window; a lost acknowledgement buffers it and replays it with the same
  context_id (at-least-once)
- A light switched off during the window sends its turn_off only; an unload
  during the window sends nothing
- Nothing is sent for a change by Linus Brain, an automation or no user, for a
  light without area, nor without consent
"""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed_exact,
)

from ..const import (
    CONF_CONTRACT_ACCEPTED,
    LIGHT_ADJUSTMENT_WINDOW_SECONDS,
    RECOVERY_PROBE_INTERVAL,
)
from . import test_degraded_mode as dm

# Fixtures shared with the degraded-mode suite (same integration, same fake
# cloud); bound to module names so pytest collects them here too
degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors

AREA_ID = dm.AREA_ID
LIGHT_ID = dm.LIGHT_ID
USER_ID = dm.USER_ID
ORPHAN_LIGHT_ID = "light.garage_lamp"

# Just before and just after the end of the window
BEFORE_END = LIGHT_ADJUSTMENT_WINDOW_SECONDS - 0.1
PAST_END = LIGHT_ADJUSTMENT_WINDOW_SECONDS + 0.1


async def _advance_exact(hass: HomeAssistant, freezer: Any, seconds: float) -> None:
    """
    Advance the frozen clock by exactly `seconds` and fire the due timers.

    dm._advance fires the timers up to 0.5 s ahead (async_fire_time_changed
    pads for the time-interval trackers): too coarse for the edge of a 3 s
    window.
    """
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


def _user() -> Context:
    """The Context of a change made by a user."""
    return Context(user_id=USER_ID)


def _adjust(
    hass: HomeAssistant,
    attributes: dict[str, Any],
    context: Context,
    entity_id: str = LIGHT_ID,
) -> None:
    """Change the attributes of a light that stays on."""
    hass.states.async_set(entity_id, "on", attributes, context=context)


def _spy_capture(light_learning: Any) -> list[str]:
    """Record every capture_light_action call, still running it."""
    calls: list[str] = []
    original = light_learning.capture_light_action

    async def _spy(entity_id, new_state, old_state, context, **kwargs):
        calls.append(entity_id)
        await original(entity_id, new_state, old_state, context, **kwargs)

    light_learning.capture_light_action = _spy
    return calls


def _light_action_posts(fake_cloud: Any) -> int:
    """Number of POSTs that reached the light_actions table."""
    return sum(
        1
        for e in fake_cloud.journal
        if e["verb"] == "POST" and e["path"] == "light_actions"
    )


# Color temperature 250 mireds = 4000 K, 400 mireds = 2500 K. A light doing
# both color and color temperature recomputes its rgb_color and hs_color when
# the temperature changes: they change here too.
_CT_BEFORE_RGB = {"rgb_color": [255, 206, 166], "hs_color": [27.2, 34.9]}
_CT_AFTER_RGB = {"rgb_color": [255, 159, 70], "hs_color": [28.6, 72.5]}

ADJUSTMENTS = [
    pytest.param(
        {"brightness": 100},
        {"brightness": 200},
        "brightness",
        {"brightness": 100},
        {"brightness": 200},
        id="brightness",
    ),
    pytest.param(
        {
            "brightness": 200,
            "color_mode": "hs",
            "hs_color": [0.0, 100.0],
            "rgb_color": [255, 0, 0],
        },
        {
            "brightness": 200,
            "color_mode": "hs",
            "hs_color": [120.0, 100.0],
            "rgb_color": [0, 255, 0],
        },
        "color",
        {"hs_color": [0.0, 100.0], "rgb_color": [255, 0, 0]},
        {"hs_color": [120.0, 100.0], "rgb_color": [0, 255, 0]},
        id="color",
    ),
    pytest.param(
        {"color_mode": "color_temp", "color_temp": 250, **_CT_BEFORE_RGB},
        {"color_mode": "color_temp", "color_temp": 400, **_CT_AFTER_RGB},
        "color_temp",
        {"color_temp": 250},
        {"color_temp": 400},
        id="color_temp_mireds_only",
    ),
    pytest.param(
        {
            "color_mode": "color_temp",
            "color_temp": 250,
            "color_temp_kelvin": 4000,
            **_CT_BEFORE_RGB,
        },
        {
            "color_mode": "color_temp",
            "color_temp": 400,
            "color_temp_kelvin": 2500,
            **_CT_AFTER_RGB,
        },
        "color_temp",
        {"color_temp": 250},
        {"color_temp": 400},
        id="color_temp_both",
    ),
    pytest.param(
        {"color_mode": "color_temp", "color_temp_kelvin": 4000, **_CT_BEFORE_RGB},
        {"color_mode": "color_temp", "color_temp_kelvin": 2500, **_CT_AFTER_RGB},
        "color_temp",
        {"color_temp": 250},
        {"color_temp": 400},
        id="color_temp_kelvin_only",
    ),
]


class TestAUserAdjustmentIsSent:
    """A user adjustment of a light of an area goes to the cloud, once."""

    @pytest.mark.parametrize(
        ("before", "after", "action_type", "old_expected", "new_expected"),
        ADJUSTMENTS,
    )
    async def test_one_row_with_its_type_and_states(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        before,
        after,
        action_type,
        old_expected,
        new_expected,
    ):
        """One row of the adjustment's type, with the states before and after."""
        degraded_hass.states.async_set(LIGHT_ID, "on", before)
        assert await setup_entry("ok") is True

        _adjust(degraded_hass, after, _user())
        await dm._advance(degraded_hass, freezer, PAST_END)

        sent = fake_cloud.received_light_actions
        assert len(sent) == 1
        row = sent[0]
        assert row["action_type"] == action_type
        assert row["entity_id"] == LIGHT_ID
        assert row["area_id"] == AREA_ID
        assert row["is_manual"] is True
        assert row["old_state"]["state"] == "on"
        assert row["new_state"]["state"] == "on"
        for key, value in old_expected.items():
            assert row["old_state"][key] == value
        for key, value in new_expected.items():
            assert row["new_state"][key] == value
        # The payload keeps its fields: no kelvin leaves Brain
        assert "color_temp_kelvin" not in row["old_state"]
        assert "color_temp_kelvin" not in row["new_state"]
        assert_no_unexpected_errors()

    async def test_a_dragged_slider_is_one_send_of_its_final_value(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """50, 80, 120, 180 one second apart: one send, 50 -> 180, after 3 s."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 50})
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]
        captures = _spy_capture(light_learning)
        posts_before = _light_action_posts(fake_cloud)

        for index, brightness in enumerate((80, 120, 180)):
            if index:
                await _advance_exact(degraded_hass, freezer, 1)
            _adjust(degraded_hass, {"brightness": brightness}, _user())
            await degraded_hass.async_block_till_done()

        await _advance_exact(degraded_hass, freezer, BEFORE_END)
        assert captures == []
        assert fake_cloud.received_light_actions == []

        await _advance_exact(degraded_hass, freezer, PAST_END - BEFORE_END)
        assert captures == [LIGHT_ID]
        assert _light_action_posts(fake_cloud) - posts_before == 1
        sent = fake_cloud.received_light_actions
        assert len(sent) == 1
        assert sent[0]["action_type"] == "brightness"
        assert sent[0]["old_state"]["brightness"] == 50
        assert sent[0]["new_state"]["brightness"] == 180
        assert_no_unexpected_errors()

    async def test_a_value_between_the_expired_callback_and_its_task_waits(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """
        A flush already queued never sends the value that replaced its gesture.

        The window of 150 expires: its callback runs and queues the flush
        task. Before that task runs, the slider moves to 220. The queued
        flush sends nothing; 220 leaves once its own window has passed, with
        the state before the first value.
        """
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]
        captures = _spy_capture(light_learning)

        _adjust(degraded_hass, {"brightness": 150}, _user())
        await degraded_hass.async_block_till_done()

        # Fire the expired timer, holding back the flush task it queues
        queued: list[Any] = []
        with patch.object(
            light_learning.hass, "async_create_task", side_effect=queued.append
        ):
            freezer.tick(timedelta(seconds=PAST_END))
            async_fire_time_changed_exact(degraded_hass, dt_util.utcnow())
        assert len(queued) == 1

        # A new value lands before the queued task runs
        _adjust(degraded_hass, {"brightness": 220}, _user())
        await degraded_hass.async_block_till_done()
        await queued[0]
        await degraded_hass.async_block_till_done(wait_background_tasks=True)
        assert captures == []
        assert fake_cloud.received_light_actions == []
        assert LIGHT_ID in light_learning._adjustments

        await _advance_exact(degraded_hass, freezer, BEFORE_END)
        assert captures == []

        await _advance_exact(degraded_hass, freezer, PAST_END - BEFORE_END)
        assert captures == [LIGHT_ID]
        sent = fake_cloud.received_light_actions
        assert len(sent) == 1
        assert sent[0]["old_state"]["brightness"] == 100
        assert sent[0]["new_state"]["brightness"] == 220
        assert light_learning._adjustments == {}
        assert_no_unexpected_errors()

    async def test_a_change_without_user_does_not_replace_the_last_value(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """An automation's change during the window neither re-arms nor wins."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True

        _adjust(degraded_hass, {"brightness": 150}, _user())
        await dm._advance(degraded_hass, freezer, 2)
        _adjust(degraded_hass, {"brightness": 250}, Context(parent_id=Context().id))
        await dm._advance(degraded_hass, freezer, 1.1)

        sent = fake_cloud.received_light_actions
        assert len(sent) == 1
        assert sent[0]["old_state"]["brightness"] == 100
        assert sent[0]["new_state"]["brightness"] == 150
        assert_no_unexpected_errors()

    async def test_a_gesture_back_to_its_start_sends_nothing(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """100 -> 160 -> 100 within the window: nothing changed, nothing sent."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True

        _adjust(degraded_hass, {"brightness": 160}, _user())
        await dm._advance(degraded_hass, freezer, 1)
        _adjust(degraded_hass, {"brightness": 100}, _user())
        await dm._advance(degraded_hass, freezer, PAST_END)

        assert fake_cloud.received_light_actions == []
        assert_no_unexpected_errors()

    async def test_an_update_repeating_its_value_does_not_re_arm_the_window(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """A state change with the same tracked attributes is not a new value."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]

        _adjust(degraded_hass, {"brightness": 200}, _user())
        await _advance_exact(degraded_hass, freezer, 2)
        # Same brightness, another untracked attribute: no new value
        _adjust(degraded_hass, {"brightness": 200, "friendly_name": "Lamp"}, _user())
        await _advance_exact(degraded_hass, freezer, PAST_END - 2)

        sent = fake_cloud.received_light_actions
        assert [row["new_state"]["brightness"] for row in sent] == [200]
        assert light_learning._adjustments == {}
        assert_no_unexpected_errors()

    async def test_a_lost_ack_is_buffered_then_replayed_with_its_context(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        hass_storage,
        assert_no_unexpected_errors,
    ):
        """The row reaches the cloud but its answer is lost: buffered, replayed."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]
        captures = _spy_capture(light_learning)

        original_route = fake_cloud._route
        lost: list[str] = []

        def _record_then_lose(verb, path, body):
            response = original_route(verb, path, body)
            if verb == "POST" and path == "light_actions" and not lost:
                lost.append(body["context_id"])
                raise TimeoutError("answer lost after insertion")
            return response

        with patch.object(fake_cloud, "_route", _record_then_lose):
            _adjust(degraded_hass, {"brightness": 200}, _user())
            await dm._advance(degraded_hass, freezer, PAST_END)

        assert captures == [LIGHT_ID]
        assert len(fake_cloud.received_light_actions) == 1
        assert light_learning.get_pending_count() == 1
        buffered = hass_storage["linus_brain.light_actions"]["data"]["entries"]
        assert len(buffered) == 1
        context_id = fake_cloud.received_light_actions[0]["context_id"]
        assert lost == [context_id]
        assert buffered[0]["payload"]["context_id"] == context_id

        # The cloud drops for one probe, then comes back: only time and the
        # fake cloud change, the recovery replays the buffer on its own
        fake_cloud.mode = "timeout"
        await dm._advance(degraded_hass, freezer, RECOVERY_PROBE_INTERVAL)
        fake_cloud.mode = "ok"
        await dm._advance_until(
            degraded_hass, freezer, lambda: light_learning.get_pending_count() == 0
        )

        # One production, two rows server side (at-least-once, no dedup)
        assert captures == [LIGHT_ID]
        sent = fake_cloud.received_light_actions
        assert len(sent) == 2
        assert [row["context_id"] for row in sent] == [context_id, context_id]
        assert sent[1]["new_state"]["brightness"] == 200
        assert_no_unexpected_errors()

    async def test_a_light_switched_off_in_the_window_sends_its_turn_off_only(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """The pending adjustment is dropped; the turn-off goes as usual."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True

        _adjust(degraded_hass, {"brightness": 200}, _user())
        await dm._advance(degraded_hass, freezer, 1)
        degraded_hass.states.async_set(LIGHT_ID, "off", context=_user())
        await dm._advance(degraded_hass, freezer, PAST_END)

        sent = fake_cloud.received_light_actions
        assert [row["action_type"] for row in sent] == ["turn_off"]
        assert_no_unexpected_errors()

    async def test_an_unload_in_the_window_sends_nothing_afterwards(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """A gesture still pending at unload is dropped, never sent."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True

        _adjust(degraded_hass, {"brightness": 200}, _user())
        await degraded_hass.async_block_till_done()
        assert await degraded_hass.config_entries.async_unload(config_entry.entry_id)
        await dm._advance(degraded_hass, freezer, PAST_END)

        assert fake_cloud.received_light_actions == []
        assert_no_unexpected_errors()


def _linus_brain_context(data: dict[str, Any]) -> Context:
    """A Context of a service call made by Linus Brain itself."""
    executor = data["rule_engine"].action_executor
    context = executor._new_context()
    assert executor.is_own_context(context)
    return context


class TestNothingIsSentWithoutAUserAreaOrConsent:
    """The adjustments the capture leaves alone."""

    @pytest.mark.parametrize(
        "make_context",
        [
            pytest.param(_linus_brain_context, id="linus_brain"),
            pytest.param(lambda data: Context(parent_id=Context().id), id="automation"),
            pytest.param(lambda data: Context(), id="no_user"),
        ],
    )
    async def test_change_without_user(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        make_context,
    ):
        """Linus Brain, an automation or no one: no user, nothing sent."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        context = make_context(data)
        assert context.user_id is None

        _adjust(degraded_hass, {"brightness": 200}, context)
        await degraded_hass.async_block_till_done()
        assert data["light_learning"]._adjustments == {}
        await dm._advance(degraded_hass, freezer, PAST_END)

        assert fake_cloud.received_light_actions == []
        assert data["light_learning"]._adjustments == {}
        assert_no_unexpected_errors()

    async def test_light_without_area(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """A light assigned to no area is outside what Linus Brain manages."""
        er.async_get(degraded_hass).async_get_or_create(
            "light", "test", "garage", suggested_object_id="garage_lamp"
        )
        degraded_hass.states.async_set(ORPHAN_LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)

        _adjust(degraded_hass, {"brightness": 200}, _user(), ORPHAN_LIGHT_ID)
        await degraded_hass.async_block_till_done()
        assert data["light_learning"]._adjustments == {}
        await dm._advance(degraded_hass, freezer, PAST_END)

        assert fake_cloud.received_light_actions == []
        assert data["light_learning"]._adjustments == {}
        assert_no_unexpected_errors()

    async def test_home_without_consent(
        self,
        degraded_hass,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """No consent: the adjustment is neither sent nor buffered."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        entry = dm._register_entry(degraded_hass, {CONF_CONTRACT_ACCEPTED: False})
        with patch.object(
            dm._integration_module("utils.supabase_client"),
            "async_get_clientsession",
            return_value=fake_cloud,
        ):
            assert await degraded_hass.config_entries.async_setup(entry.entry_id)
        await degraded_hass.async_block_till_done()
        data = dm._entry_data(degraded_hass, entry)
        mark = len(fake_cloud.journal)

        _adjust(degraded_hass, {"brightness": 200}, _user())
        await dm._advance(degraded_hass, freezer, PAST_END)

        assert fake_cloud.journal[mark:] == []
        assert fake_cloud.received_light_actions == []
        assert data["light_learning"].get_pending_count() == 0
        assert await degraded_hass.config_entries.async_unload(entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert_no_unexpected_errors()
