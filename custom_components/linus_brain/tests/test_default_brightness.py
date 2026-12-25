"""
The brightness of the automatic turn-on is set per area (issue public#5) — TK-958.

Key responsibilities:
- One setting per area with a light (number.linus_brain_default_brightness_
  <area>), 1 to 100 %, 100 by default, named in English and French
- Every turn-on of the area's lights by lighting (movement, occupied, a dark
  transition) runs at that value, whatever brightness the app holds, and leaves
  the lights already on as they are; back from a transition state (inactive)
  it brings them to it again
- The relative dim of inactive, the turn-offs and the actions on the lights
  already on are not touched
- The value comes back after a restart, a cloud sync (successful or failed)
  never changes it, and an unreadable or out-of-range value turns on at 100 %

Unit tests drive the real ActionExecutor and RuleEngine (only the service is
mocked); the scenario class drives the real integration on the real Home
Assistant event bus (fixtures of test_degraded_mode.py).
"""

import copy
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.light import ColorMode
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant_custom_component.common import (
    async_mock_service,
    mock_restore_cache_with_extra_data,
)

from ..const import CONF_CONTRACT_ACCEPTED, DEFAULT_AUTOLIGHT_APP, DOMAIN
from ..utils.action_executor import ActionExecutor
from ..utils.area_manager import AreaManager, valid_turn_on_brightness
from ..utils.rule_engine import RuleEngine
from . import test_degraded_mode as dm
from .test_manual_light_off import _light_services, _motion, _past_cooldown

AREA = "salon"
NUMBER_ID = f"number.linus_brain_default_brightness_{dm.AREA_ID}"

degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors

TURN_ON = {"service": "light.turn_on", "domain": "light", "area": "current"}
TURN_ON_80 = {**TURN_ON, "data": {"brightness_pct": 80}}
DIM = {**TURN_ON, "data": {"brightness_step_pct": -10}}


def _lights(hass: HomeAssistant, **states: str) -> list[str]:
    """Set lights light.<name> to their state, dimmable unless named onoff*."""
    for name, state in states.items():
        modes = (
            [ColorMode.ONOFF] if name.startswith("onoff") else [ColorMode.BRIGHTNESS]
        )
        hass.states.async_set(f"light.{name}", state, {"supported_color_modes": modes})
    return [f"light.{name}" for name in states]


def _executor(hass: HomeAssistant, entity_ids: list[str]) -> ActionExecutor:
    resolver = MagicMock()
    resolver.resolve_entity = MagicMock(return_value=entity_ids)
    return ActionExecutor(hass, resolver)


class TestTheValue:
    """Which values the area keeps; any other turns on at 100 %."""

    @pytest.mark.parametrize(
        ("value", "kept"),
        [(50, 50), (50.0, 50), ("50", 50), (1, 1), (100, 100), (33.4, 33)],
    )
    def test_valid_values(self, value, kept):
        manager = AreaManager(MagicMock())
        assert manager.set_turn_on_brightness(AREA, value) == kept
        assert manager.get_turn_on_brightness(AREA) == kept

    @pytest.mark.parametrize(
        "value", [None, 0, 0.4, 101, 150, -5, "abc", "", True, float("nan")]
    )
    def test_unusable_values_turn_on_at_100(self, value):
        manager = AreaManager(MagicMock())
        manager.set_turn_on_brightness(AREA, 50)
        assert manager.set_turn_on_brightness(AREA, value) == 100
        assert manager.get_turn_on_brightness(AREA) == 100
        assert valid_turn_on_brightness(value) is None

    def test_an_area_never_set_turns_on_at_100(self):
        assert AreaManager(MagicMock()).get_turn_on_brightness("bureau") == 100


class TestThePriority:
    """TK-994: the household's value, else the learned one, else 100 %."""

    def test_household_then_learned_then_default(self):
        manager = AreaManager(MagicMock())
        assert manager.get_turn_on_brightness_with_source(AREA) == (100, "default")
        assert manager.set_learned_turn_on_brightness(AREA, 40) == 40
        assert manager.get_turn_on_brightness_with_source(AREA) == (40, "learned")
        assert manager.get_turn_on_brightness(AREA) == 40
        assert manager.set_turn_on_brightness(AREA, 70) == 70
        assert manager.get_turn_on_brightness_with_source(AREA) == (70, "user")
        manager.set_learned_turn_on_brightness(AREA, 20)
        assert manager.get_turn_on_brightness_with_source(AREA) == (70, "user")
        assert manager.get_learned_turn_on_brightness(AREA) == 20

    def test_clearing_the_household_value_hands_back_to_learning(self):
        manager = AreaManager(MagicMock())
        manager.set_turn_on_brightness(AREA, 100)
        manager.set_learned_turn_on_brightness(AREA, 40)
        assert manager.clear_turn_on_brightness(AREA) == 40
        assert manager.get_turn_on_brightness_with_source(AREA) == (40, "learned")
        manager.set_learned_turn_on_brightness(AREA, None)
        assert manager.get_turn_on_brightness_with_source(AREA) == (100, "default")

    @pytest.mark.parametrize("value", [None, 0, 101, "abc", True])
    def test_unusable_learned_value_is_forgotten(self, value):
        manager = AreaManager(MagicMock())
        manager.set_learned_turn_on_brightness(AREA, 40)
        assert manager.set_learned_turn_on_brightness(AREA, value) is None
        assert manager.get_learned_turn_on_brightness(AREA) is None
        assert manager.learned_turn_on_brightness_areas() == set()

    def test_an_unusable_household_value_falls_back_to_the_learned_one(self):
        manager = AreaManager(MagicMock())
        manager.set_learned_turn_on_brightness(AREA, 40)
        assert manager.set_turn_on_brightness(AREA, 150) == 40


class TestTheExecutor:
    """The real ActionExecutor, given the area's brightness."""

    async def test_turns_on_at_the_area_brightness(self, hass):
        lights = _lights(hass, a="off", b="off")
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50
        )
        assert [c.data for c in calls] == [{"entity_id": lights, "brightness_pct": 50}]

    @pytest.mark.parametrize(
        "data", [{"brightness_pct": 80}, {"brightness": 200}, {}], ids=str
    )
    async def test_the_app_brightness_does_not_decide(self, hass, data):
        lights = _lights(hass, a="off")
        app = {
            "activity_actions": {"movement": {"actions": [{**TURN_ON, "data": data}]}}
        }
        stored = copy.deepcopy(app)
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions(
            app["activity_actions"]["movement"]["actions"],
            AREA,
            turn_on_brightness_pct=50,
        )
        assert calls[0].data == {"entity_id": lights, "brightness_pct": 50}
        assert app == stored, "the stored app must not change"

    async def test_lights_already_on_keep_their_brightness(self, hass):
        _lights(hass, a="on", b="off", c="unavailable")
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, ["light.a", "light.b", "light.c"]).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50
        )
        assert calls[0].data["entity_id"] == ["light.b", "light.c"]

    async def test_every_light_on_makes_no_call(self, hass):
        lights = _lights(hass, a="on", b="on")
        calls = async_mock_service(hass, "light", "turn_on")
        ok = await _executor(hass, lights).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50
        )
        assert ok is True
        assert calls == []

    async def test_relight_brings_lights_already_on_to_the_brightness(self, hass):
        lights = _lights(hass, a="on", b="off")
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50, relight_lit_lights=True
        )
        assert calls[0].data == {"entity_id": lights, "brightness_pct": 50}

    async def test_on_off_light_still_turns_on(self, hass):
        """HA drops the brightness of an on/off light (filter_turn_on_params)."""
        lights = _lights(hass, onoff_a="off", b="off")
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50
        )
        assert calls[0].data["entity_id"] == lights

    async def test_group_is_expanded_before_the_lit_lights_are_dropped(self, hass):
        """A group is on as soon as one member is: its other members turn on."""
        _lights(hass, a="on", b="off")
        hass.states.async_set(
            "light.group", "on", {"entity_id": ["light.a", "light.b"]}
        )
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, ["light.group"]).execute_actions(
            [TURN_ON], AREA, turn_on_brightness_pct=50
        )
        assert calls[0].data["entity_id"] == ["light.b"]

    @pytest.mark.parametrize(
        "action",
        [
            DIM,
            {
                **TURN_ON,
                "filter_entities_by_state": "on",
                "data": {"brightness_pct": 80},
            },
        ],
        ids=["relative-step", "lights-already-on"],
    )
    async def test_actions_that_do_not_turn_on_are_untouched(self, hass, action):
        lights = _lights(hass, a="on")
        hass.states.async_set("light.a", "on", {"brightness": 200})
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions(
            [action], AREA, turn_on_brightness_pct=50
        )
        assert "brightness_pct" not in calls[0].data or (
            calls[0].data["brightness_pct"] == 80
        )
        assert {k: v for k, v in calls[0].data.items() if k != "entity_id"} == action[
            "data"
        ]

    async def test_turn_off_is_untouched(self, hass):
        lights = _lights(hass, a="on")
        calls = async_mock_service(hass, "light", "turn_off")
        off = {"service": "light.turn_off", "domain": "light", "area": "current"}
        await _executor(hass, lights).execute_actions(
            [off], AREA, turn_on_brightness_pct=50
        )
        assert calls[0].data == {"entity_id": lights}

    async def test_without_a_brightness_the_action_runs_as_written(self, hass):
        """The negative case: no area brightness, the app's and every light."""
        lights = _lights(hass, a="on", b="off")
        calls = async_mock_service(hass, "light", "turn_on")
        await _executor(hass, lights).execute_actions([TURN_ON_80], AREA)
        assert calls[0].data == {"entity_id": lights, "brightness_pct": 80}


def _engine(hass: HomeAssistant, state: dict[str, Any]) -> RuleEngine:
    """The real RuleEngine, ActionExecutor and AreaManager on the default app."""
    tracker = MagicMock()
    tracker.get_activity = MagicMock(side_effect=lambda a: state["activity"])
    tracker.async_evaluate_activity = AsyncMock(side_effect=lambda a: state["activity"])
    tracker.get_activity_start = MagicMock(side_effect=lambda a: state["start"])
    tracker._activities = {"inactive": {"is_transition_state": True}}
    storage = MagicMock()
    storage.get_app = MagicMock(return_value=copy.deepcopy(DEFAULT_AUTOLIGHT_APP))
    area_manager = AreaManager(hass)
    area_manager.get_area_environmental_state = MagicMock(
        return_value={"is_dark": True}
    )
    engine = RuleEngine(hass, "entry", tracker, storage, area_manager)
    engine._assignments = {AREA: {"area_id": AREA, "app_id": "automatic_lighting"}}
    engine._feature_switch_on = MagicMock(return_value=True)
    engine.condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    engine.action_executor.entity_resolver.resolve_entity = MagicMock(
        return_value=["light.a", "light.b"]
    )
    return engine


def _enter(state: dict[str, Any], activity: str) -> None:
    state["activity"] = activity
    state["start"] = state["start"] + timedelta(minutes=1)


class TestTheRuleEngine:
    """Every automatic turn-on of the area follows its setting."""

    @pytest.fixture
    def state(self) -> dict[str, Any]:
        return {"activity": "movement", "start": datetime.now().astimezone()}

    @pytest.mark.parametrize("activity", ["movement", "occupied"])
    async def test_entry_turns_on_at_the_setting(self, hass, state, activity):
        _lights(hass, a="off", b="off")
        state["activity"] = activity
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA)
        assert [c.data["brightness_pct"] for c in calls] == [50]

    async def test_area_never_set_turns_on_at_100(self, hass, state):
        _lights(hass, a="off", b="off")
        calls = async_mock_service(hass, "light", "turn_on")
        await _engine(hass, state)._async_evaluate_and_execute(AREA)
        assert calls[0].data == {
            "entity_id": ["light.a", "light.b"],
            "brightness_pct": 100,
        }

    async def test_dark_transition_leaves_lights_already_on(self, hass, state):
        """The self-correction and a dark transition turn on the others only."""
        _lights(hass, a="off", b="off")
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA)
        _lights(hass, a="on", b="off")
        _past_cooldown(engine)
        engine._last_environmental_action.clear()
        await engine._async_evaluate_and_execute(AREA, is_environmental=True)
        assert [c.data for c in calls][1] == {
            "entity_id": ["light.b"],
            "brightness_pct": 50,
        }

    async def test_back_from_inactive_brings_lights_to_the_setting(self, hass, state):
        """The dim of inactive is Linus Brain's own: movement undoes it."""
        _lights(hass, a="off", b="off")
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        coordinator = MagicMock()
        coordinator.previous_activities = {}
        engine.hass.data[DOMAIN] = {"entry": {"coordinator": coordinator}}
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA)
        _lights(hass, a="on", b="on")
        for light in ("light.a", "light.b"):
            hass.states.async_set(
                light,
                "on",
                {"supported_color_modes": [ColorMode.BRIGHTNESS], "brightness": 128},
            )
        coordinator.previous_activities[AREA] = "movement"
        _enter(state, "inactive")
        await engine._async_evaluate_and_execute(AREA)
        coordinator.previous_activities[AREA] = "inactive"
        _enter(state, "movement")
        _past_cooldown(engine)
        await engine._async_evaluate_and_execute(AREA)
        assert [c.data for c in calls] == [
            {"entity_id": ["light.a", "light.b"], "brightness_pct": 50},
            {"entity_id": ["light.a", "light.b"], "brightness_step_pct": -10},
            {"entity_id": ["light.a", "light.b"], "brightness_pct": 50},
        ]

    async def test_a_new_entry_leaves_lights_already_on(self, hass, state):
        """The negative case of the relight: an entry not from inactive."""
        _lights(hass, a="on", b="off")
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        coordinator = MagicMock()
        coordinator.previous_activities = {AREA: "empty"}
        engine.hass.data[DOMAIN] = {"entry": {"coordinator": coordinator}}
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA)
        assert calls[0].data == {"entity_id": ["light.b"], "brightness_pct": 50}

    async def test_dark_transition_after_inactive_leaves_lights_already_on(
        self, hass, state
    ):
        """previous_activity stays inactive until the next activity change.

        A movement while the room is bright runs nothing, and a lamp turned on
        by hand at 30 % must keep it when the room turns dark: only the entry
        back from inactive brings the lights to the setting.
        """
        _lights(hass, a="on", b="off")
        hass.states.async_set(
            "light.a",
            "on",
            {"supported_color_modes": [ColorMode.BRIGHTNESS], "brightness": 77},
        )
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        coordinator = MagicMock()
        coordinator.previous_activities = {AREA: "inactive"}
        engine.hass.data[DOMAIN] = {"entry": {"coordinator": coordinator}}
        _past_cooldown(engine)
        engine._last_environmental_action.clear()
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA, is_environmental=True)
        assert [c.data for c in calls] == [
            {"entity_id": ["light.b"], "brightness_pct": 50}
        ]

    async def test_another_app_keeps_its_actions_as_written(self, hass, state):
        """The setting belongs to automatic lighting: another app is untouched."""
        _lights(hass, a="on", b="off")
        engine = _engine(hass, state)
        engine.area_manager.set_turn_on_brightness(AREA, 50)
        other = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
        other["app_id"] = "reading_light"
        for activity in ("movement", "occupied"):
            other["activity_actions"][activity]["actions"][0]["data"] = {
                "brightness_pct": 80
            }
        engine.app_storage.get_app = MagicMock(return_value=other)
        engine._assignments = {AREA: {"area_id": AREA, "app_id": "reading_light"}}
        coordinator = MagicMock()
        coordinator.previous_activities = {AREA: "inactive"}
        engine.hass.data[DOMAIN] = {"entry": {"coordinator": coordinator}}
        calls = async_mock_service(hass, "light", "turn_on")
        await engine._async_evaluate_and_execute(AREA)
        assert [c.data for c in calls] == [
            {"entity_id": ["light.a", "light.b"], "brightness_pct": 80}
        ]


class TestTheEntity:
    """The setting on the real integration and the real event bus."""

    async def test_translations(self, hass, enable_custom_integrations):
        for language, expected in (
            ("en", "Automatic lighting brightness - {area_name}"),
            ("fr", "Luminosité de la lumière automatique - {area_name}"),
        ):
            translations = await async_get_translations(
                hass, language, "entity", [DOMAIN]
            )
            key = f"component.{DOMAIN}.entity.number.turn_on_brightness.name"
            assert translations[key] == expected

    async def test_created_at_100_with_its_bounds(
        self, degraded_hass, config_entry, setup_entry, assert_no_unexpected_errors
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        state = hass.states.get(NUMBER_ID)
        assert state is not None, [s.entity_id for s in hass.states.async_all("number")]
        assert float(state.state) == 100
        assert state.attributes["min"] == 1
        assert state.attributes["max"] == 100
        assert state.attributes["step"] == 1
        assert state.attributes["unit_of_measurement"] == "%"
        entry = er.async_get(hass).async_get(NUMBER_ID)
        assert entry.unique_id == f"{DOMAIN}_default_brightness_{dm.AREA_ID}"
        assert_no_unexpected_errors()

    async def test_set_value_turns_the_lights_on_at_it(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        engine = dm._entry_data(hass, config_entry)["rule_engine"]
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": NUMBER_ID, "value": 50},
            blocking=True,
        )
        assert float(hass.states.get(NUMBER_ID).state) == 50
        turn_on, _ = await _light_services(hass)
        await _motion(hass, engine, "on")
        assert [c.data["brightness_pct"] for c in turn_on] == [50]
        assert_no_unexpected_errors()

    @pytest.mark.parametrize(
        ("restored", "expected"),
        [(50, 50), (150, 100), (0, 100), ("abc", 100)],
        ids=["valid", "above", "below", "unreadable"],
    )
    async def test_restart_restores_a_usable_value_only(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        restored,
        expected,
    ):
        hass = degraded_hass
        mock_restore_cache_with_extra_data(
            hass,
            [
                (
                    State(NUMBER_ID, str(restored)),
                    {
                        "native_value": restored,
                        "native_min_value": 1,
                        "native_max_value": 100,
                        "native_step": 1,
                        "native_unit_of_measurement": "%",
                    },
                )
            ],
        )
        assert await setup_entry("ok") is True
        engine = dm._entry_data(hass, config_entry)["rule_engine"]
        assert float(hass.states.get(NUMBER_ID).state) == expected
        turn_on, _ = await _light_services(hass)
        await _motion(hass, engine, "on")
        assert [c.data["brightness_pct"] for c in turn_on] == [expected]

    @pytest.mark.parametrize("sync", ["success", "failure"])
    async def test_cloud_sync_does_not_change_the_setting(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
        sync,
    ):
        """An app synced with brightness_pct 80, or a failed sync: still 50."""
        hass = degraded_hass
        assert await setup_entry("ok") is True
        data = dm._entry_data(hass, config_entry)
        engine = data["rule_engine"]
        await hass.services.async_call(
            "number", "set_value", {"entity_id": NUMBER_ID, "value": 50}, blocking=True
        )
        cloud_app = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
        for activity in ("movement", "occupied"):
            cloud_app["activity_actions"][activity]["actions"][0]["data"] = {
                "brightness_pct": 80
            }
        supabase = MagicMock()
        supabase.fetch_activity_types = AsyncMock(return_value={})
        if sync == "success":
            supabase.fetch_app_with_actions = AsyncMock(return_value=cloud_app)
        else:
            supabase.fetch_app_with_actions = AsyncMock(
                side_effect=TimeoutError("cloud down")
            )
        await engine.app_storage.async_sync_from_cloud(supabase, "instance", [AREA])
        if sync == "success":
            app = engine.app_storage.get_app("automatic_lighting")
            assert app["activity_actions"]["movement"]["actions"][0]["data"] == {
                "brightness_pct": 80
            }
        turn_on, _ = await _light_services(hass)
        await _motion(hass, engine, "on")
        assert [c.data["brightness_pct"] for c in turn_on] == [50]
        assert float(hass.states.get(NUMBER_ID).state) == 50


def _restore(hass: HomeAssistant, native: Any, **extra: Any) -> None:
    """Seed the restore cache of the setting: TK-958 data, plus TK-994 keys."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(NUMBER_ID, str(native)),
                {
                    "native_value": native,
                    "native_min_value": 1,
                    "native_max_value": 100,
                    "native_step": 1,
                    "native_unit_of_measurement": "%",
                    **extra,
                },
            )
        ],
    )


def _setting(hass: HomeAssistant) -> tuple[float, str, int | None]:
    state = hass.states.get(NUMBER_ID)
    return (
        float(state.state),
        state.attributes["turn_on_brightness_source"],
        state.attributes["learned_turn_on_brightness"],
    )


LEARNED_40 = [{"area_id": dm.AREA_ID, "brightness_pct": 40, "samples": 5}]


class TestLearnedValueOnTheEntity:
    """TK-994: the entity shows the applied value and its source."""

    async def test_new_format_restores_the_learned_value_offline(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        _restore(hass, 55, user_value=None, learned_value=55)
        assert await setup_entry("http_503") is True
        assert _setting(hass) == (55, "learned", 55)

    async def test_new_format_restores_both_values(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        _restore(hass, 30, user_value=30, learned_value=55)
        assert await setup_entry("http_503") is True
        assert _setting(hass) == (30, "user", 55)

    async def test_a_fresher_cloud_answer_wins_over_the_restored_value(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        _restore(hass, 55, user_value=None, learned_value=55)
        assert await setup_entry("ok") is True  # the cloud answers []
        assert _setting(hass) == (100, "default", None)

    async def test_restored_learned_value_needs_the_consent(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        hass.config_entries.async_update_entry(
            config_entry, data={CONF_CONTRACT_ACCEPTED: False}
        )
        _restore(hass, 55, user_value=None, learned_value=55)
        assert await setup_entry("ok") is True
        assert _setting(hass) == (100, "default", None)

    @pytest.mark.parametrize("old", [100, 40])
    async def test_old_format_value_stays_the_household_s(
        self, degraded_hass, config_entry, setup_entry, fake_cloud, old
    ):
        """Stored before TK-994: 100 included, the household keeps the hand."""
        hass = degraded_hass
        _restore(hass, old)
        fake_cloud.learned_rows = LEARNED_40
        assert await setup_entry("ok") is True
        assert _setting(hass) == (old, "user", 40)
        engine = dm._entry_data(hass, config_entry)["rule_engine"]
        turn_on, _ = await _light_services(hass)
        await _motion(hass, engine, "on")
        assert [c.data["brightness_pct"] for c in turn_on] == [old]

    async def test_the_service_hands_back_to_the_learned_value(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        _restore(hass, 100)
        fake_cloud.learned_rows = LEARNED_40
        assert await setup_entry("ok") is True
        assert _setting(hass) == (100, "user", 40)
        await hass.services.async_call(
            DOMAIN,
            "use_learned_turn_on_brightness",
            {"entity_id": NUMBER_ID},
            blocking=True,
        )
        assert _setting(hass) == (40, "learned", 40)
        engine = dm._entry_data(hass, config_entry)["rule_engine"]
        turn_on, _ = await _light_services(hass)
        await _motion(hass, engine, "on")
        assert [c.data["brightness_pct"] for c in turn_on] == [40]

    async def test_the_service_without_learned_value_is_100(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        assert await setup_entry("ok") is True
        await hass.services.async_call(
            "number", "set_value", {"entity_id": NUMBER_ID, "value": 50}, blocking=True
        )
        assert _setting(hass) == (50, "user", None)
        await hass.services.async_call(
            DOMAIN,
            "use_learned_turn_on_brightness",
            {"entity_id": NUMBER_ID},
            blocking=True,
        )
        assert _setting(hass) == (100, "default", None)

    @pytest.mark.parametrize(
        "stored", [None, 150, "abc"], ids=["absent", "above", "unreadable"]
    )
    async def test_never_touched_area_learns_by_itself(
        self, degraded_hass, config_entry, setup_entry, fake_cloud, stored
    ):
        hass = degraded_hass
        if stored is not None:
            _restore(hass, stored)
        fake_cloud.learned_rows = LEARNED_40
        assert await setup_entry("ok") is True
        assert _setting(hass) == (40, "learned", 40)

    async def test_both_values_are_kept_for_the_restart(
        self, degraded_hass, config_entry, setup_entry, fake_cloud
    ):
        hass = degraded_hass
        fake_cloud.learned_rows = LEARNED_40
        assert await setup_entry("ok") is True
        await hass.services.async_call(
            "number", "set_value", {"entity_id": NUMBER_ID, "value": 70}, blocking=True
        )
        entity = hass.data["entity_components"]["number"].get_entity(NUMBER_ID)
        stored = entity.extra_restore_state_data.as_dict()
        assert stored["native_value"] == 70
        assert stored["user_value"] == 70
        assert stored["learned_value"] == 40
