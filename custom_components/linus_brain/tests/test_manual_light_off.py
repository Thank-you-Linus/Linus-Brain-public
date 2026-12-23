"""
A light turned off by hand stays off until the room is empty (#49), and the
enter actions run once per entry (#43) — TK-943.

Key responsibilities:
- A turn-off made by someone else (Dashboard, switch, phone app, a group
  turned off by hand, an integration reporting more than 5 s after a Linus
  Brain call) suspends the area: no turn-on, dimming nor brightness turn-off
  until it is empty
- A turn-off made by Linus Brain (its own Context, as id or parent) never
  suspends it, nor does a group that follows its members with a fresh
  Context (Linus Dashboard's group); the brightness self-correction of #4 is
  left as it was
- An empty area lifts the suspension, its own turn-off still runs, and the
  next entry turns the lights on again
- A light turned back on by hand during the suspension stays on
- The suspension is shown on the activity sensor (manual_off_suspended)
- #43: a reading or a motion that changes nothing replays no enter action,
  movement then occupied with the same actions does not either; a dark
  transition and a new entry do

Unit tests drive the real RuleEngine, ActionExecutor and AreaManager
suspension; the scenario class drives the real integration on the real Home
Assistant event bus (fixtures of test_degraded_mode.py).
"""

import asyncio
import copy
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import Context, HomeAssistant, State
from pytest_homeassistant_custom_component.common import async_mock_service

from ..const import DEFAULT_AUTOLIGHT_APP, DOMAIN
from ..switch import LinusBrainFeatureSwitch
from ..utils import rule_engine as rule_engine_module
from ..utils.activity_tracker import ActivityTracker
from ..utils.area_manager import AreaManager
from ..utils.rule_engine import RuleEngine
from . import test_degraded_mode as dm

AREA = "salon"
LIGHT = "light.salon_spot"
GROUP = "light.salon_all"

TURN_ON = [{"service": "light.turn_on", "domain": "light", "area": "current"}]
DIM = [
    {
        "service": "light.turn_on",
        "domain": "light",
        "area": "current",
        "data": {"brightness_step_pct": -10},
    }
]
TURN_OFF = [{"service": "light.turn_off", "domain": "light", "area": "current"}]
DARK = [{"condition": "area_state", "area_id": "current", "attribute": "is_dark"}]


def _app(occupied_actions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The automatic lighting app: on when dark, dim when inactive, off when empty."""
    return {
        "app_id": "autolight",
        "activity_actions": {
            "movement": {
                "conditions": DARK,
                "actions": TURN_ON,
                "on_exit": TURN_OFF,
                "logic": "and",
            },
            "occupied": {
                "conditions": DARK,
                "actions": occupied_actions or TURN_ON,
                "logic": "and",
            },
            "inactive": {"conditions": [], "actions": DIM, "logic": "and"},
            "empty": {"conditions": [], "actions": TURN_OFF, "logic": "and"},
        },
    }


class _Room:
    """The salon as the engine sees it: its activity, entry and darkness.

    Each activity change is a new entry (a new activity_start), the way
    ActivityTracker stamps it.
    """

    def __init__(self) -> None:
        self.activity = "movement"
        self.start = datetime(2026, 12, 22, 20, 0).astimezone()
        self.dark = True
        self.lights_on = True

    def enter(self, activity: str) -> None:
        self.activity = activity
        self.start = self.start + timedelta(minutes=1)


def _tracker(room: _Room) -> MagicMock:
    tracker = MagicMock()
    tracker.async_initialize = AsyncMock()
    tracker.get_activity = MagicMock(side_effect=lambda area_id: room.activity)
    tracker.async_evaluate_activity = AsyncMock(
        side_effect=lambda area_id: room.activity
    )
    tracker.get_activity_start = MagicMock(side_effect=lambda area_id: room.start)
    tracker._activities = {"inactive": {"is_transition_state": True}}
    return tracker


def _area_manager(room: _Room) -> AreaManager:
    """The real AreaManager suspension, the room read from the test."""
    manager = AreaManager(MagicMock())
    manager.get_area_entities = MagicMock(return_value=[])
    manager.get_area_environmental_state = MagicMock(
        side_effect=lambda area_id: {
            "is_dark": room.dark,
            "bright_off_suspended": manager.is_bright_off_suspended(area_id),
            "manual_off_suspended": manager.is_manual_off_suspended(area_id),
        }
    )
    manager.get_area_illuminance = MagicMock(return_value=5.0)
    manager.area_light_is_on = MagicMock(side_effect=lambda area_id: room.lights_on)
    return manager


@pytest.fixture
def room() -> _Room:
    return _Room()


@pytest.fixture
def engine(room: _Room, monkeypatch: pytest.MonkeyPatch) -> RuleEngine:
    """A rule engine on the salon, its switch on, its services recorded."""
    monkeypatch.setattr(rule_engine_module, "DEBOUNCE_SECONDS", 0)
    hass = MagicMock()
    hass.data = {}
    switch = MagicMock()
    switch.state = "on"
    hass.states.get = MagicMock(return_value=switch)
    hass.services.async_call = AsyncMock()
    storage = MagicMock()
    storage.get_app = MagicMock(return_value=_app())
    engine = RuleEngine(hass, "entry", _tracker(room), storage, _area_manager(room))
    engine._assignments = {AREA: {"area_id": AREA, "app_id": "autolight"}}
    engine.condition_evaluator.evaluate_conditions = AsyncMock(
        side_effect=lambda conditions, area_id, logic: room.dark or not conditions
    )
    engine.action_executor.execute_actions = AsyncMock(return_value=True)
    return engine


def _runs(engine: RuleEngine) -> list[list[dict[str, Any]]]:
    """The actions the engine ran, in order."""
    return [c.args[0] for c in engine.action_executor.execute_actions.call_args_list]


def _off(engine: RuleEngine, context: Context | None, entity: str = LIGHT) -> bool:
    """A light of the salon going from on to off with this Context.

    GROUP lists its members in its state, as a light group does.
    """
    attributes = {"entity_id": [LIGHT]} if entity == GROUP else {}
    return engine.handle_light_change(
        entity,
        AREA,
        State(entity, "off", attributes),
        State(entity, "on", attributes),
        context,
    )


def _suspended(engine: RuleEngine) -> bool:
    return engine.area_manager.is_manual_off_suspended(AREA)


async def _evaluate(engine: RuleEngine, *, environmental: bool = False) -> None:
    await engine._async_evaluate_and_execute(AREA, is_environmental=environmental)


def _past_cooldown(engine: RuleEngine) -> None:
    """Move the last run of the salon's rules past every cooldown."""
    for key in list(engine._last_triggered):
        engine._last_triggered[key] -= timedelta(hours=1)


class TestWhoTurnedTheLightOff:
    """Only a turn-off made by someone else suspends the area."""

    @pytest.mark.parametrize(
        "context",
        [
            Context(user_id="dashboard-user"),  # Dashboard, phone app
            Context(),  # physical switch reported by its integration
            Context(parent_id=Context().id),  # an automation of the user
            None,
        ],
        ids=["user", "device", "other-automation", "no-context"],
    )
    def test_external_turn_off_suspends(self, engine, context):
        assert _off(engine, context) is True
        assert _suspended(engine) is True

    def test_own_turn_off_does_not_suspend(self, engine):
        """The Context of Linus Brain's call, on the light and as a parent."""
        own = engine.action_executor._new_context()
        assert _off(engine, own) is False
        assert _off(engine, Context(parent_id=own.id)) is False
        assert _suspended(engine) is False

    def test_group_following_own_turn_off_does_not_suspend(self, engine):
        """Linus Dashboard's group recomputes its state with a fresh Context.

        Linus Brain drops the group from its target when it turns all its
        members off (ActionExecutor._drop_redundant_groups); the group then
        writes its own state, not called, with a Context Linus Brain never made.
        """
        own = engine.action_executor._new_context()
        assert _off(engine, own, LIGHT) is False
        assert _off(engine, Context(), GROUP) is False
        assert _suspended(engine) is False

    def test_group_turned_off_by_hand_suspends_once(self, engine):
        """The group never decides; its first member, with the user's Context, does."""
        user = Context(user_id="dashboard-user")
        assert _off(engine, user, GROUP) is False
        assert _off(engine, user, LIGHT) is True
        assert _off(engine, user, "light.salon_lampe") is False
        assert _suspended(engine) is True

    def test_late_bridge_report_counts_as_external(self, engine):
        """A report after 5 s carries a fresh Context: the accepted limit.

        Home Assistant keeps a call's Context on an entity for
        CONTEXT_RECENT_TIME_SECONDS (5 s, homeassistant/helpers/entity.py);
        a later report cannot be told from a turn-off by hand (no time guard,
        decision of Julien, 2026-12-22).
        """
        engine.action_executor._new_context()
        assert _off(engine, Context()) is True

    @pytest.mark.parametrize(
        ("old", "new"),
        [("off", "off"), ("on", "on"), ("unavailable", "off"), (None, "off")],
    )
    def test_only_on_to_off_counts(self, engine, old, new):
        old_state = State(LIGHT, old) if old else None
        assert (
            engine.handle_light_change(
                LIGHT, AREA, State(LIGHT, new), old_state, Context()
            )
            is False
        )
        assert _suspended(engine) is False

    def test_empty_area_is_not_suspended(self, engine, room):
        room.activity = "empty"
        assert _off(engine, Context(user_id="u")) is False
        assert _suspended(engine) is False

    def test_switch_off_is_not_suspended(self, engine):
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="off"))
        assert _off(engine, Context(user_id="u")) is False
        assert _suspended(engine) is False

    def test_area_without_assignment_is_not_suspended(self, engine):
        engine._assignments = {}
        assert _off(engine, Context(user_id="u")) is False
        assert _suspended(engine) is False


class TestSuspendedArea:
    """A suspended area stays as the user left it until it is empty."""

    async def test_no_turn_on_after_motion_or_dark_reading(self, engine, room):
        _off(engine, Context(user_id="u"))
        await _evaluate(engine)
        room.enter("occupied")
        await _evaluate(engine)
        await _evaluate(engine, environmental=True)
        assert _runs(engine) == []

    async def test_no_dimming_when_inactive(self, engine, room):
        _off(engine, Context(user_id="u"))
        room.enter("inactive")
        await _evaluate(engine)
        assert _runs(engine) == []

    async def test_empty_turns_off_lifts_and_next_entry_turns_on(self, engine, room):
        _off(engine, Context(user_id="u"))
        room.enter("empty")
        await _evaluate(engine)
        assert _runs(engine) == [TURN_OFF]
        assert _suspended(engine) is False
        room.enter("movement")
        _past_cooldown(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_OFF, TURN_ON]

    async def test_light_turned_back_on_by_hand_stays_on(self, engine, room):
        """No brightness turn-off for a light the user turned back on."""
        _off(engine, Context(user_id="u"))
        room.lights_on = True
        assert engine._exit_verdict(AREA) == "manual turn-off"

    def test_turn_off_cancels_a_pending_brightness_exit(self, engine):
        task = MagicMock()
        task.done = MagicMock(return_value=False)
        engine._exit_timeout_tasks[AREA] = task
        _off(engine, Context(user_id="u"))
        task.cancel.assert_called_once()

    def test_suspension_is_in_the_environmental_state(self, engine):
        manager = AreaManager(MagicMock())
        manager.suspend_manual_off(AREA)
        assert manager.is_manual_off_suspended(AREA) is True
        manager.release_manual_off_suspension(AREA)
        assert manager.is_manual_off_suspended(AREA) is False
        _off(engine, Context(user_id="u"))
        state = engine.area_manager.get_area_environmental_state(AREA)
        assert state["manual_off_suspended"] is True

    async def test_own_turn_off_leaves_the_self_correction(self, engine, room):
        """Linus Brain's brightness turn-off (#4) is not a manual one."""
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON]
        own = engine.action_executor._new_context()
        assert _off(engine, own) is False
        engine._self_correction_due.add(AREA)
        await _evaluate(engine, environmental=True)
        assert _runs(engine) == [TURN_ON, TURN_ON]


class TestOncePerEntry:
    """#43: an enter action runs once per entry of its activity."""

    async def test_motion_past_the_cooldown_does_not_replay(self, engine):
        await _evaluate(engine)
        _past_cooldown(engine)
        await _evaluate(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON]

    async def test_movement_then_occupied_same_actions_does_not_replay(
        self, engine, room
    ):
        await _evaluate(engine)
        room.enter("occupied")
        _past_cooldown(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON]

    async def test_default_app_movement_then_occupied_through_the_executor(
        self, hass: HomeAssistant
    ):
        """The default app's equal movement/occupied actions stay equal once run.

        Goes through the real ActionExecutor (only the service call is mocked):
        it used to write ``entity_id`` into the stored app's ``data``, so the
        movement actions no longer equalled occupied's and the occupied entry
        turned the lights back to 100 %.
        """
        app = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
        movement = app["activity_actions"]["movement"]["actions"]
        assert movement == app["activity_actions"]["occupied"]["actions"]
        state = {"activity": "movement", "start": datetime.now().astimezone()}
        tracker = MagicMock()
        tracker.get_activity = MagicMock(side_effect=lambda a: state["activity"])
        tracker.async_evaluate_activity = AsyncMock(
            side_effect=lambda a: state["activity"]
        )
        tracker.get_activity_start = MagicMock(side_effect=lambda a: state["start"])
        tracker._activities = {"inactive": {"is_transition_state": True}}
        storage = MagicMock()
        storage.get_app = MagicMock(return_value=app)
        area_manager = MagicMock()
        area_manager.is_manual_off_suspended = MagicMock(return_value=False)
        area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )
        engine = RuleEngine(hass, "entry", tracker, storage, area_manager)
        engine._assignments = {AREA: {"area_id": AREA, "app_id": app["app_id"]}}
        engine._feature_switch_on = MagicMock(return_value=True)
        engine.condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
        engine.action_executor.entity_resolver.resolve_entity = MagicMock(
            return_value=["light.a", "light.b"]
        )
        calls = async_mock_service(hass, "light", "turn_on")

        await engine._async_evaluate_and_execute(AREA)
        assert len(calls) == 1
        assert "entity_id" not in movement[0]["data"]
        state["activity"] = "occupied"
        state["start"] = state["start"] + timedelta(minutes=5)
        _past_cooldown(engine)
        await engine._async_evaluate_and_execute(AREA)
        assert len(calls) == 1

    async def test_occupied_with_other_actions_runs(self, engine, room):
        other = [{"service": "scene.turn_on", "domain": "scene", "area": "current"}]
        engine.app_storage.get_app = MagicMock(return_value=_app(other))
        await _evaluate(engine)
        room.enter("occupied")
        _past_cooldown(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON, other]

    async def test_dark_transition_runs_again(self, engine):
        await _evaluate(engine)
        _past_cooldown(engine)
        await _evaluate(engine, environmental=True)
        assert _runs(engine) == [TURN_ON, TURN_ON]

    async def test_back_from_inactive_runs_again(self, engine, room):
        await _evaluate(engine)
        room.enter("inactive")
        await _evaluate(engine)
        room.enter("movement")
        _past_cooldown(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON, DIM, TURN_ON]

    async def test_failed_run_does_not_count(self, engine):
        engine.action_executor.execute_actions = AsyncMock(return_value=False)
        await _evaluate(engine)
        _past_cooldown(engine)
        engine.action_executor.execute_actions = AsyncMock(return_value=True)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON]

    async def test_cancelled_run_does_not_count(self, engine):
        """A debounced evaluation cancelled during its service call did not run."""
        engine.action_executor.execute_actions = AsyncMock(
            side_effect=asyncio.CancelledError
        )
        with pytest.raises(asyncio.CancelledError):
            await _evaluate(engine)
        assert AREA not in engine._enter_runs
        engine.action_executor.execute_actions = AsyncMock(return_value=True)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON]

    async def test_switch_turned_back_on_runs_again(self, engine, hass: HomeAssistant):
        """Turning the area's switch off then on again plays the entry again.

        Same presence (same activity_start): the switch's immediate evaluation
        must not be swallowed by the once-per-entry guard (Hermes review, PR #68).
        """
        entry = MagicMock()
        entry.entry_id = "entry"
        hass.data[DOMAIN] = {"entry": {"rule_engine": engine}}
        switch = LinusBrainFeatureSwitch(
            hass, entry, AREA, "autolight", {"name": "Autolight"}
        )
        switch.async_write_ha_state = MagicMock()
        switch._attr_is_on = True
        await _evaluate(engine)
        await switch.async_turn_off()
        _past_cooldown(engine)
        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert _runs(engine) == [TURN_ON, TURN_ON]
        _past_cooldown(engine)
        await _evaluate(engine)
        assert _runs(engine) == [TURN_ON, TURN_ON]

    async def test_switch_already_on_keeps_the_entry(self, engine, hass: HomeAssistant):
        """A turn_on on a switch already on is not a reactivation."""
        entry = MagicMock()
        entry.entry_id = "entry"
        hass.data[DOMAIN] = {"entry": {"rule_engine": engine}}
        switch = LinusBrainFeatureSwitch(
            hass, entry, AREA, "autolight", {"name": "Autolight"}
        )
        switch.async_write_ha_state = MagicMock()
        switch._attr_is_on = True
        await _evaluate(engine)
        _past_cooldown(engine)
        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert _runs(engine) == [TURN_ON]

    async def test_disable_area_forgets_the_entry(self, engine):
        await _evaluate(engine)
        assert AREA in engine._enter_runs
        await engine.disable_area(AREA)
        assert AREA not in engine._enter_runs


class TestOccupiedEntryIsDated:
    """The real ActivityTracker dates an entry reached through its threshold.

    Without a date, the once-per-entry guard of #43 cannot hold in occupied.
    """

    async def test_threshold_entry_has_its_start(self, freezer):
        activities = {
            "empty": {"detection_conditions": [], "duration_threshold_seconds": 0},
            "movement": {
                "detection_conditions": [{"type": "state"}],
                "duration_threshold_seconds": 0,
                "timeout_seconds": 60,
            },
            "occupied": {
                "detection_conditions": [{"type": "state"}],
                "duration_threshold_seconds": 60,
                "timeout_seconds": 300,
            },
        }
        storage = MagicMock()
        storage.get_activities = MagicMock(return_value=activities)
        evaluator = MagicMock()
        evaluator.evaluate_conditions = AsyncMock(return_value=True)
        hass = MagicMock()
        hass.states.get = MagicMock(return_value=None)
        tracker = ActivityTracker(hass, storage, evaluator)

        assert await tracker.async_evaluate_activity(AREA) == "movement"
        threshold_start = tracker._area_states[AREA]["threshold_start"]
        freezer.tick(timedelta(seconds=61))
        assert await tracker.async_evaluate_activity(AREA) == "occupied"
        assert tracker.get_activity_start(AREA) == threshold_start
        assert tracker.get_activity_duration(AREA) >= 61


# ---------------------------------------------------------------------------
# Scenario on the real event bus
# ---------------------------------------------------------------------------

degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors


async def _light_services(hass: HomeAssistant) -> tuple[list, list]:
    """Mock light.turn_on/turn_off and switch the salon's automation on."""
    turn_on = async_mock_service(hass, "light", "turn_on")
    turn_off = async_mock_service(hass, "light", "turn_off")
    await dm._turn_feature(hass, True)
    turn_on.clear()
    turn_off.clear()
    return turn_on, turn_off


async def _motion(hass: HomeAssistant, engine: Any, state: str) -> None:
    hass.states.async_set(dm.MOTION_ID, state, {"device_class": "motion"})
    await hass.async_block_till_done()
    for task in list(engine._debounce_tasks.values()):
        await task
    await hass.async_block_till_done()


class TestOnTheRealBus:
    """The whole path: event bus → event listener → rule engine → sensor."""

    async def test_user_turn_off_suspends_own_does_not(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        data = dm._entry_data(hass, config_entry)
        engine = data["rule_engine"]
        area_manager = engine.area_manager
        turn_on, _ = await _light_services(hass)

        await _motion(hass, engine, "on")
        assert len(turn_on) == 1
        hass.states.async_set(dm.LIGHT_ID, "on")
        await hass.async_block_till_done()

        # Linus Brain's own turn-off: no suspension
        own = engine.action_executor._new_context()
        hass.states.async_set(dm.LIGHT_ID, "off", context=own)
        await hass.async_block_till_done()
        assert area_manager.is_manual_off_suspended(dm.AREA_ID) is False
        hass.states.async_set(dm.LIGHT_ID, "on")
        await hass.async_block_till_done()

        # The user's turn-off: suspended, shown on the activity sensor
        hass.states.async_set(dm.LIGHT_ID, "off", context=Context(user_id=dm.USER_ID))
        await hass.async_block_till_done()
        assert area_manager.is_manual_off_suspended(dm.AREA_ID) is True
        sensor = next(
            s
            for s in hass.states.async_all("sensor")
            if "manual_off_suspended" in s.attributes
        )
        assert sensor.attributes["manual_off_suspended"] is True

        # Motion again past the cooldown: the light stays off
        freezer.tick(timedelta(seconds=rule_engine_module.COOLDOWN_SECONDS + 1))
        await _motion(hass, engine, "off")
        await _motion(hass, engine, "on")
        assert len(turn_on) == 1
        assert_no_unexpected_errors()

    async def test_motion_past_the_cooldown_does_not_replay(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """#43 with the real ActivityTracker: one turn-on per presence."""
        hass = degraded_hass
        assert await setup_entry("ok") is True
        engine = dm._entry_data(hass, config_entry)["rule_engine"]
        turn_on, _ = await _light_services(hass)

        await _motion(hass, engine, "on")
        freezer.tick(timedelta(seconds=rule_engine_module.COOLDOWN_SECONDS + 1))
        await _motion(hass, engine, "off")
        await _motion(hass, engine, "on")
        assert len(turn_on) == 1
        assert_no_unexpected_errors()
