"""
Manual light actions that correct a recent action of Linus Brain (TK-992).

Each manual light action sent to the cloud (category 2) carries
`is_brain_correction`: whether it goes against Linus Brain's last light action
in the same area, at most BRAIN_CORRECTION_WINDOW_SECONDS earlier. The unit
tests drive BrainActionLog with an injected clock; the end-to-end tests drive
the real integration setup, the real event bus, the real EventListener and
LightLearning, and the real timers (fixtures of test_degraded_mode.py): only
the HTTP session is faked and only the frozen clock moves. Linus Brain's own
changes carry a real Context of ActionExecutor._new_context.

Key responsibilities:
- CA1: a manual turn-off of a light Brain turned on is marked within the
  window (inclusive), not one second after it, also when the light reports
  Brain's turn_on in two steps (off -> on, then on -> on at its brightness)
- CA2: turn-on after a Brain turn-off, brightness after a Brain turn-on or
  dimming, the last Brain action only, a grouped adjustment judged at its start
- CA3: other area, no Brain action, same direction, color, Brain action later
  than the manual one, Brain's own commands (recorded, never sent), groups
- CA4: the field is a bool in every payload, kept through the buffer replay
- CA5: the promise states it with the window of const.py
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from ..const import (
    BRAIN_CORRECTION_WINDOW_SECONDS,
    LIGHT_ADJUSTMENT_WINDOW_SECONDS,
    RECOVERY_PROBE_INTERVAL,
)
from ..utils.brain_corrections import (
    BRAIN_BRIGHTNESS,
    BRAIN_TURN_OFF,
    BRAIN_TURN_ON,
    BrainActionLog,
)
from . import test_degraded_mode as dm
from .test_light_adjustment_capture import _advance_exact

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
KITCHEN_ID = "cuisine"
KITCHEN_LIGHT_ID = "light.cuisine_lamp"
GROUP_ID = "light.salon_group"

WINDOW = BRAIN_CORRECTION_WINDOW_SECONDS
# A grouped adjustment is sent this long after its last value
PAST_ADJUSTMENT = LIGHT_ADJUSTMENT_WINDOW_SECONDS + 0.1

ACTION_TYPES = ["turn_on", "turn_off", "brightness", "color_temp", "color"]


class _Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# ---------------------------------------------------------------------------
# BrainActionLog alone
# ---------------------------------------------------------------------------


class TestBrainActionLog:
    """The log's rules, with an injected clock."""

    def test_window_is_inclusive_then_closes(self):
        """CA1: marked at t0 + 600 s exactly, not at t0 + 601 s."""
        clock = _Clock()
        log = BrainActionLog(clock)
        log.record(AREA_ID, BRAIN_TURN_ON)
        clock.t += WINDOW
        assert log.is_correction(AREA_ID, "turn_off") is True
        clock.t += 1
        assert log.is_correction(AREA_ID, "turn_off") is False

    def test_entry_purged_on_read_once_out_of_the_window(self):
        clock = _Clock()
        log = BrainActionLog(clock)
        log.record(AREA_ID, BRAIN_TURN_ON)
        clock.t += WINDOW + 1
        assert log.is_correction(AREA_ID, "turn_off") is False
        assert log._last == {}

    def test_one_entry_per_area_last_record_wins(self):
        clock = _Clock()
        log = BrainActionLog(clock)
        log.record(AREA_ID, BRAIN_TURN_ON)
        log.record(AREA_ID, BRAIN_TURN_OFF)
        log.record(KITCHEN_ID, BRAIN_TURN_ON)
        assert set(log._last) == {AREA_ID, KITCHEN_ID}
        assert log.is_correction(AREA_ID, "turn_off") is False
        assert log.is_correction(AREA_ID, "turn_on") is True

    def test_brightness_of_the_same_call_keeps_its_turn_on(self):
        """One call reported off -> on, then on -> on at its brightness."""
        clock = _Clock()
        log = BrainActionLog(clock)
        log.record(AREA_ID, BRAIN_TURN_ON, "call-1")
        clock.t += 1
        log.record(AREA_ID, BRAIN_BRIGHTNESS, "call-1")
        assert log._last[AREA_ID][:2] == (BRAIN_TURN_ON, 1000.0)
        assert log.is_correction(AREA_ID, "turn_off") is True
        assert log.is_correction(AREA_ID, "brightness") is True

    @pytest.mark.parametrize("command_id", ["call-2", None])
    def test_brightness_of_another_call_replaces_the_entry(self, command_id):
        log = BrainActionLog(_Clock())
        log.record(AREA_ID, BRAIN_TURN_ON, "call-1")
        log.record(AREA_ID, BRAIN_BRIGHTNESS, command_id)
        assert log._last[AREA_ID][0] == BRAIN_BRIGHTNESS
        assert log.is_correction(AREA_ID, "turn_off") is False

    def test_turn_off_of_the_same_call_replaces_the_entry(self):
        """Only a brightness change is folded into the call's entry."""
        log = BrainActionLog(_Clock())
        log.record(AREA_ID, BRAIN_BRIGHTNESS, "call-1")
        log.record(AREA_ID, BRAIN_TURN_OFF, "call-1")
        assert log.is_correction(AREA_ID, "turn_on") is True

    @pytest.mark.parametrize(
        ("brain", "manual", "expected"),
        [
            (BRAIN_TURN_ON, "turn_off", True),
            (BRAIN_TURN_OFF, "turn_on", True),
            (BRAIN_TURN_ON, "brightness", True),
            (BRAIN_BRIGHTNESS, "brightness", True),
            (BRAIN_TURN_ON, "turn_on", False),
            (BRAIN_TURN_OFF, "turn_off", False),
            (BRAIN_BRIGHTNESS, "turn_off", False),
            (BRAIN_BRIGHTNESS, "turn_on", False),
            (BRAIN_TURN_OFF, "brightness", False),
            (BRAIN_TURN_ON, "color", False),
            (BRAIN_TURN_ON, "color_temp", False),
            (BRAIN_BRIGHTNESS, "color", False),
            (BRAIN_BRIGHTNESS, "color_temp", False),
        ],
    )
    def test_opposite_gestures(self, brain, manual, expected):
        log = BrainActionLog(_Clock())
        log.record(AREA_ID, brain)
        assert log.is_correction(AREA_ID, manual) is expected

    def test_other_area_and_no_action_are_not_corrections(self):
        log = BrainActionLog(_Clock())
        assert log.is_correction(AREA_ID, "turn_off") is False
        log.record(KITCHEN_ID, BRAIN_TURN_ON)
        assert log.is_correction(AREA_ID, "turn_off") is False

    def test_at_in_the_past_judges_from_the_start_of_the_gesture(self):
        clock = _Clock()
        log = BrainActionLog(clock)
        log.record(AREA_ID, BRAIN_TURN_ON)
        start = clock.t + WINDOW - 2
        clock.t += WINDOW + 1
        assert log.is_correction(AREA_ID, "brightness", at=start) is True

    def test_brain_action_later_than_at_does_not_count(self):
        clock = _Clock()
        log = BrainActionLog(clock)
        at = clock.t
        clock.t += 1
        log.record(AREA_ID, BRAIN_TURN_ON)
        assert log.is_correction(AREA_ID, "turn_off", at=at) is False

    def test_default_clock_is_monotonic(self, monkeypatch):
        from ..utils import brain_corrections

        monkeypatch.setattr(brain_corrections.time, "monotonic", lambda: 42.0)
        assert BrainActionLog().now() == 42.0


# ---------------------------------------------------------------------------
# End to end: real EventListener -> LightLearning -> fake cloud
# ---------------------------------------------------------------------------


def _user() -> Context:
    """The Context of a change made by a user."""
    return Context(user_id=USER_ID)


def _brain(hass: HomeAssistant, entry: Any) -> Context:
    """A Context of a service call made by Linus Brain itself."""
    executor = dm._entry_data(hass, entry)["rule_engine"].action_executor
    context = executor._new_context()
    assert executor.own_command_id(context) == context.id
    return context


async def _set(
    hass: HomeAssistant,
    state: str,
    context: Context,
    attributes: dict[str, Any] | None = None,
    entity_id: str = LIGHT_ID,
) -> None:
    """Change a light and let the listener's tasks settle."""
    hass.states.async_set(entity_id, state, attributes or {}, context=context)
    await hass.async_block_till_done()


async def _tick(hass: HomeAssistant, freezer: Any, seconds: float) -> None:
    """Move the frozen clock (time.monotonic included), firing no timer."""
    freezer.tick(timedelta(seconds=seconds))
    await hass.async_block_till_done()


def _sent(fake_cloud: Any) -> list[tuple[str, str, bool]]:
    """(entity_id, action_type, is_brain_correction) of each row received."""
    return [
        (row["entity_id"], row["action_type"], row["is_brain_correction"])
        for row in fake_cloud.received_light_actions
    ]


def _brain_log(hass: HomeAssistant, entry: Any) -> BrainActionLog:
    return dm._entry_data(hass, entry)["coordinator"].brain_action_log


def _add_light(
    hass: HomeAssistant, unique_id: str, object_id: str, area_id: str
) -> None:
    """Register one more light in an area, before the setup."""
    entry = er.async_get(hass).async_get_or_create(
        "light", "test", unique_id, suggested_object_id=object_id
    )
    er.async_get(hass).async_update_entity(entry.entity_id, area_id=area_id)


@pytest.fixture
def kitchen(degraded_hass: HomeAssistant) -> None:
    """A second area, holding one light, off."""
    area = ar.async_get(degraded_hass).async_create("Cuisine")
    assert area.id == KITCHEN_ID
    _add_light(degraded_hass, "kitchen_lamp", "cuisine_lamp", KITCHEN_ID)
    degraded_hass.states.async_set(KITCHEN_LIGHT_ID, "off")


class TestTurnOffAfterBrainTurnOn:
    """CA1 end to end, the frozen clock moving the log's clock."""

    @pytest.mark.parametrize(
        ("delay", "expected"),
        [
            pytest.param(WINDOW - 1, True, id="within_window"),
            pytest.param(WINDOW + 1, False, id="past_window"),
        ],
    )
    async def test_turn_off_after_brain_turn_on(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        delay,
        expected,
    ):
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))
        await _tick(degraded_hass, freezer, delay)
        await _set(degraded_hass, "off", _user())

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_off", expected)]
        assert_no_unexpected_errors()

    @pytest.mark.parametrize(
        ("same_call", "expected"),
        [
            pytest.param(True, True, id="brightness_of_the_same_call"),
            pytest.param(False, False, id="brightness_of_another_call"),
        ],
    )
    async def test_turn_off_after_brain_turn_on_reported_in_two_steps(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        same_call,
        expected,
    ):
        """A Brain turn_on reported off -> on, then on -> on at its brightness.

        The second event of the same call keeps the turn_on; a later dimming
        by another Brain call replaces it (the last Brain action decides).
        """
        assert await setup_entry("ok") is True
        context = _brain(degraded_hass, config_entry)
        await _set(degraded_hass, "on", context, {"brightness": 3})
        await _tick(degraded_hass, freezer, 1)
        if not same_call:
            context = _brain(degraded_hass, config_entry)
        await _set(degraded_hass, "on", context, {"brightness": 200})
        await _tick(degraded_hass, freezer, 30)
        await _set(degraded_hass, "off", _user())

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_off", expected)]
        assert_no_unexpected_errors()

    async def test_the_frozen_clock_drives_the_log(
        self, degraded_hass, config_entry, setup_entry, freezer
    ):
        """freezer moves time.monotonic, the log's default clock."""
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        before = log.now()
        await _tick(degraded_hass, freezer, WINDOW)
        assert log.now() - before == pytest.approx(WINDOW)


class TestManualActionsMarked:
    """CA2: the manual actions that go against Brain's last action."""

    async def test_turn_on_after_brain_turn_off(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 200})
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "off", _brain(degraded_hass, config_entry))
        await _tick(degraded_hass, freezer, 30)
        await _set(degraded_hass, "on", _user(), {"brightness": 200})

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_on", True)]
        assert_no_unexpected_errors()

    async def test_brightness_after_brain_turn_on(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        assert await setup_entry("ok") is True
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 100},
        )
        await _tick(degraded_hass, freezer, 30)
        await _set(degraded_hass, "on", _user(), {"brightness": 200})
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        assert _sent(fake_cloud) == [(LIGHT_ID, "brightness", True)]
        assert_no_unexpected_errors()

    async def test_brightness_after_brain_dimming(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 200})
        assert await setup_entry("ok") is True
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 60},
        )
        await _tick(degraded_hass, freezer, 30)
        await _set(degraded_hass, "on", _user(), {"brightness": 180})
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        assert _sent(fake_cloud) == [(LIGHT_ID, "brightness", True)]
        assert_no_unexpected_errors()

    async def test_turn_off_after_brain_turn_off_then_turn_on(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """Only Brain's last action counts: its turn-on."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 200})
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "off", _brain(degraded_hass, config_entry))
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 200},
        )
        await _tick(degraded_hass, freezer, 10)
        await _set(degraded_hass, "off", _user())

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_off", True)]
        assert_no_unexpected_errors()

    @pytest.mark.parametrize(
        ("start", "expected"),
        [
            pytest.param(WINDOW - 2, True, id="started_in_window_sent_after"),
            pytest.param(WINDOW + 1, False, id="started_past_window"),
        ],
    )
    async def test_grouped_adjustment_judged_at_its_start(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        start,
        expected,
    ):
        """Started at t0 + 598 s and sent at t0 + 601 s: still a correction."""
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 100},
        )
        t0 = log.now()
        await _tick(degraded_hass, freezer, start)
        await _set(degraded_hass, "on", _user(), {"brightness": 150})
        await _tick(degraded_hass, freezer, 1)
        await _set(degraded_hass, "on", _user(), {"brightness": 200})
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        assert log.now() - t0 > WINDOW
        assert _sent(fake_cloud) == [(LIGHT_ID, "brightness", expected)]
        assert_no_unexpected_errors()


class TestManualActionsNotMarked:
    """CA3: the manual actions that do not correct Brain."""

    async def test_other_area(
        self,
        degraded_hass,
        kitchen,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        degraded_hass.states.async_set(KITCHEN_LIGHT_ID, "on")
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))
        await _set(degraded_hass, "off", _user(), entity_id=KITCHEN_LIGHT_ID)

        assert _sent(fake_cloud) == [(KITCHEN_LIGHT_ID, "turn_off", False)]
        assert_no_unexpected_errors()

    async def test_no_brain_action(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _user())
        await _set(degraded_hass, "off", _user())

        assert _sent(fake_cloud) == [
            (LIGHT_ID, "turn_on", False),
            (LIGHT_ID, "turn_off", False),
        ]
        assert_no_unexpected_errors()

    async def test_turn_on_after_brain_turn_on(
        self,
        degraded_hass,
        kitchen,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """Same direction: Brain turned a light on, the user another one."""
        _add_light(degraded_hass, "lamp2", "salon_lamp2", AREA_ID)
        degraded_hass.states.async_set("light.salon_lamp2", "off")
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))
        await _set(degraded_hass, "on", _user(), entity_id="light.salon_lamp2")

        assert _sent(fake_cloud) == [("light.salon_lamp2", "turn_on", False)]
        assert_no_unexpected_errors()

    async def test_turn_off_after_brain_dimming(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 200})
        assert await setup_entry("ok") is True
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 60},
        )
        await _set(degraded_hass, "off", _user())

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_off", False)]
        assert_no_unexpected_errors()

    async def test_color_after_brain_turn_on(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        assert await setup_entry("ok") is True
        before = {
            "brightness": 200,
            "color_mode": "hs",
            "hs_color": [0.0, 100.0],
            "rgb_color": [255, 0, 0],
        }
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry), before)
        await _set(
            degraded_hass,
            "on",
            _user(),
            {**before, "hs_color": [120.0, 100.0], "rgb_color": [0, 255, 0]},
        )
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        assert _sent(fake_cloud) == [(LIGHT_ID, "color", False)]
        assert_no_unexpected_errors()

    async def test_turn_off_after_brain_turn_on_then_turn_off(
        self,
        degraded_hass,
        kitchen,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """Only Brain's last action counts: its turn-off."""
        _add_light(degraded_hass, "lamp2", "salon_lamp2", AREA_ID)
        degraded_hass.states.async_set("light.salon_lamp2", "on")
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))
        await _set(degraded_hass, "off", _brain(degraded_hass, config_entry))
        await _set(degraded_hass, "off", _user(), entity_id="light.salon_lamp2")

        assert _sent(fake_cloud) == [("light.salon_lamp2", "turn_off", False)]
        assert_no_unexpected_errors()

    async def test_brain_action_after_the_start_of_the_gesture(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """Brain dims during a user's gesture: the gesture began before it."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        await _set(degraded_hass, "on", _user(), {"brightness": 200})
        await _tick(degraded_hass, freezer, 1)
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"brightness": 60},
        )
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        assert _sent(fake_cloud) == [(LIGHT_ID, "brightness", False)]
        assert_no_unexpected_errors()

    async def test_brain_command_is_recorded_never_sent(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))

        assert fake_cloud.received_light_actions == []
        assert log._last[AREA_ID][0] == BRAIN_TURN_ON
        assert log.is_correction(AREA_ID, "turn_off") is True
        assert_no_unexpected_errors()

    @pytest.mark.parametrize(
        "make_context",
        [
            pytest.param(lambda: Context(), id="no_user"),
            pytest.param(lambda: Context(parent_id=Context().id), id="automation"),
            pytest.param(_user, id="user"),
        ],
    )
    async def test_change_not_made_by_brain_is_not_recorded(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        freezer,
        make_context,
    ):
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        await _set(degraded_hass, "on", make_context())
        assert log._last == {}

    async def test_group_with_brain_context_is_not_recorded(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        _add_light(degraded_hass, "group", "salon_group", AREA_ID)
        degraded_hass.states.async_set(GROUP_ID, "off", {"entity_id": [LIGHT_ID]})
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        await _set(
            degraded_hass,
            "on",
            _brain(degraded_hass, config_entry),
            {"entity_id": [LIGHT_ID]},
            entity_id=GROUP_ID,
        )

        assert log._last == {}
        assert fake_cloud.received_light_actions == []
        assert_no_unexpected_errors()

    async def test_brain_change_to_unavailable_is_not_recorded(
        self, degraded_hass, config_entry, setup_entry, freezer
    ):
        assert await setup_entry("ok") is True
        log = _brain_log(degraded_hass, config_entry)
        await _set(degraded_hass, "unavailable", _brain(degraded_hass, config_entry))
        assert log._last == {}


class TestFieldAlwaysSent:
    """CA4: every manual action carries the field, a bool."""

    @pytest.mark.parametrize(
        ("before_state", "before", "after_state", "after", "action_type"),
        [
            pytest.param("off", {}, "on", {"brightness": 100}, "turn_on"),
            pytest.param("on", {"brightness": 100}, "off", {}, "turn_off"),
            pytest.param(
                "on",
                {"brightness": 100},
                "on",
                {"brightness": 200},
                "brightness",
            ),
            pytest.param(
                "on",
                {"color_mode": "color_temp", "color_temp": 250},
                "on",
                {"color_mode": "color_temp", "color_temp": 400},
                "color_temp",
            ),
            pytest.param(
                "on",
                {"color_mode": "hs", "hs_color": [0.0, 100.0]},
                "on",
                {"color_mode": "hs", "hs_color": [120.0, 100.0]},
                "color",
            ),
        ],
    )
    async def test_every_action_type_carries_a_bool(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        before_state,
        before,
        after_state,
        after,
        action_type,
    ):
        assert {action_type} <= set(ACTION_TYPES)
        degraded_hass.states.async_set(LIGHT_ID, before_state, before)
        assert await setup_entry("ok") is True
        await _set(degraded_hass, after_state, _user(), after)
        await _advance_exact(degraded_hass, freezer, PAST_ADJUSTMENT)

        rows = fake_cloud.received_light_actions
        assert [row["action_type"] for row in rows] == [action_type]
        assert rows[0]["is_brain_correction"] is False
        assert_no_unexpected_errors()

    async def test_field_kept_through_the_buffer_replay(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        hass_storage,
        assert_no_unexpected_errors,
    ):
        """A send that fails is buffered and replayed with the field."""
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]
        await _set(degraded_hass, "on", _brain(degraded_hass, config_entry))

        fake_cloud.mode = "timeout"
        await _set(degraded_hass, "off", _user())
        await degraded_hass.async_block_till_done(wait_background_tasks=True)

        assert fake_cloud.received_light_actions == []
        buffered = hass_storage["linus_brain.light_actions"]["data"]["entries"]
        assert [e["payload"]["is_brain_correction"] for e in buffered] == [True]

        # Only time and the fake cloud change: the recovery replays on its own
        await dm._advance(degraded_hass, freezer, RECOVERY_PROBE_INTERVAL)
        fake_cloud.mode = "ok"
        await dm._advance_until(
            degraded_hass, freezer, lambda: light_learning.get_pending_count() == 0
        )

        assert _sent(fake_cloud) == [(LIGHT_ID, "turn_off", True)]
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# CA5: the promise
# ---------------------------------------------------------------------------


def _normalized(text: str) -> str:
    """Spaces and line breaks reduced: a sentence may be cut across two lines."""
    return " ".join(text.split())


class TestPromise:
    """PROMESSE.md / PROMISE.md state the marker in one sentence."""

    COMPONENT = Path(__file__).resolve().parent.parent
    MINUTES = BRAIN_CORRECTION_WINDOW_SECONDS // 60
    SENTENCE = {
        "PROMESSE.md": "Chaque geste manuel envoyé au cloud indique s'il défait une"
        " action de Linus Brain faite dans la même zone au plus {minutes} minutes"
        " plus tôt : c'est ce qui permettra à Linus d'apprendre de vos corrections.",
        "PROMISE.md": "Each manual change sent to the cloud says whether it undoes an"
        " action of Linus Brain made in the same area at most {minutes} minutes"
        " earlier: this is what will let Linus learn from your corrections.",
    }

    def test_window_is_a_whole_number_of_minutes(self):
        assert BRAIN_CORRECTION_WINDOW_SECONDS % 60 == 0
        assert self.MINUTES == 10

    @pytest.mark.parametrize("name", ["PROMESSE.md", "PROMISE.md"])
    def test_promise_states_the_marker(self, name):
        text = _normalized((self.COMPONENT / name).read_text(encoding="utf-8"))
        assert self.SENTENCE[name].format(minutes=self.MINUTES) in text
