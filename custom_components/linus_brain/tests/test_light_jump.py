"""
Lux jump of Linus Brain's own turn-ons (issue #50, step 2, TK-956).

Key responsibilities:
- A turn-on caused by Linus Brain (its own Context), from every light of the
  area off, with stable natural light, gives one jump: the last reading of the
  window minus the reading before the turn-on
- Never a measure from a turn-on by someone else or of an unknown origin, nor
  from a lux variation alone (decision of Julien, 2026-12-23)
- A light group never decides: Linus Dashboard's group (fresh Context, after
  its members) and a Home Assistant group (Brain's Context, before them) let
  the measure through; a group turned on by a user cancels or refuses it
- Natural light: the reading in force when the stability window began counts,
  a single step in the window is not stable, a first reading in it neither
- Negative cases: another light already on, natural light not stable, no
  reading after the turn-on, no jump, no sensor, listening for too short a
  time, another light change during the window, a shutdown
- The sender: nothing without consent or instance, exactly (area, jump) sent,
  insights reloaded only when the cloud answers a margin
- With a learned margin, replayed through the real rule engine: the lamps
  alone (above the app's limit, below the learned one) never turn the lights
  off; daylight above the learned limit does, after the exit delay
- A learned margin survives an unreachable cloud, restart included (timeout,
  HTTP 503), through the real I/O path, without error logs
- The integration, through the real event bus: an own turn-on reaches the
  cloud as {p_area_id, p_jump_lux} and the learned margin applies to the area;
  a user's turn-on sends nothing; without consent, no meter
"""

import asyncio
import importlib
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import Context, State
from homeassistant.helpers import entity_registry as er

from ..const import (
    CONF_CONTRACT_ACCEPTED,
    LIGHT_JUMP_GROUP_SECONDS,
    LIGHT_JUMP_STABLE_SECONDS,
    LIGHT_JUMP_STABLE_TOLERANCE_LUX,
    LIGHT_JUMP_WINDOW_SECONDS,
)
from ..utils.light_jump import LightJumpMeter, cloud_recorder
from . import test_degraded_mode as dm
from .conftest import RULE_ENGINE_MODULES

degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors

AREA = "salon"
LAMP = "light.salon_lamp"
SPOT = "light.salon_spot"
GROUP = "light.salon_group"
GROUP_ATTRS = {"entity_id": [LAMP, SPOT]}


class Bench:
    """A meter on fake states, a fake clock and a fake scheduler."""

    def __init__(
        self, lights: tuple[str, ...] = (LAMP, SPOT), group: bool = False
    ) -> None:
        self.now = 0.0
        self.lux: float | None = 10.0
        self.states: dict[str, State] = {e: State(e, "off") for e in lights}
        if group:
            self.states[GROUP] = State(GROUP, "off", GROUP_ATTRS)
        self.own: set[str] = set()
        self.jumps: list[tuple[str, float]] = []
        self.timers: list[tuple[float, Callable[[], None]]] = []
        self.cancelled = 0
        self.meter = LightJumpMeter(
            read_lux=lambda area: self.lux if area == AREA else None,
            area_lights=lambda area: list(self.states) if area == AREA else [],
            light_state=self.states.get,
            own_command=self._own_command,
            on_jump=lambda area, jump: self.jumps.append((area, jump)),
            call_later=self._call_later,
            clock=lambda: self.now,
        )

    def _call_later(self, delay: float, action: Callable[[], None]):
        timer = (self.now + delay, action)
        self.timers.append(timer)

        def cancel() -> None:
            self.cancelled += 1
            self.timers.remove(timer)

        return cancel

    def _own_command(self, context: Context | None) -> str | None:
        """As ActionExecutor.own_command_id, on the bench's own calls."""
        if context is None:
            return None
        if context.id in self.own:
            return context.id
        if context.parent_id in self.own:
            return context.parent_id
        return None

    def own_context(self) -> Context:
        context = Context()
        self.own.add(context.id)
        return context

    def advance(self, seconds: float) -> None:
        self.now += seconds
        for timer in [t for t in self.timers if t[0] <= self.now]:
            self.timers.remove(timer)
            timer[1]()

    def reading(self, lux: float) -> None:
        self.lux = lux
        self.meter.illuminance_changed(AREA)

    def turn(self, entity_id: str, state: str, context: Context | None) -> None:
        old = self.states[entity_id]
        new = State(entity_id, state, old.attributes)
        self.states[entity_id] = new
        self.meter.light_changed(entity_id, AREA, new, old, context)

    def ready(self) -> "Bench":
        """Listening long enough, natural light stable at 10 lx."""
        self.advance(LIGHT_JUMP_STABLE_SECONDS)
        return self

    def own_turn_on_measured(self, after: float = 90.0) -> None:
        self.turn(LAMP, "on", self.own_context())
        self.advance(3)
        self.reading(after)
        self.advance(LIGHT_JUMP_WINDOW_SECONDS)


class TestOwnTurnOn:
    def test_gives_the_jump_after_the_window(self):
        bench = Bench().ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.advance(3)
        bench.reading(60)
        bench.reading(90.04)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS - 4)
        assert bench.jumps == []  # the window is still open
        bench.advance(1)
        assert bench.jumps == [(AREA, 80.0)]

    def test_a_group_command_is_one_measure(self):
        bench = Bench().ready()
        context = bench.own_context()
        bench.turn(LAMP, "on", context)
        bench.advance(LIGHT_JUMP_GROUP_SECONDS)
        # another light of the same call: the same Context
        bench.turn(SPOT, "on", context)
        bench.reading(150)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == [(AREA, 140.0)]

    def test_a_member_of_the_same_call_through_a_child_context(self):
        """A script or a group fanning out passes the call as parent_id."""
        bench = Bench().ready()
        context = bench.own_context()
        bench.turn(LAMP, "on", Context(parent_id=context.id))
        bench.advance(1)
        bench.turn(SPOT, "on", context)
        bench.reading(150)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == [(AREA, 140.0)]

    def test_another_linus_call_within_the_group_seconds_cancels(self):
        """Two independent rules of Linus Brain a second apart: no jump."""
        bench = Bench().ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.advance(1)
        bench.turn(SPOT, "on", bench.own_context())
        bench.reading(150)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.cancelled == 1
        assert bench.timers == []

    def test_stable_within_the_tolerance(self):
        bench = Bench()
        bench.reading(10)
        bench.advance(LIGHT_JUMP_STABLE_SECONDS)
        bench.reading(10 + LIGHT_JUMP_STABLE_TOLERANCE_LUX)
        bench.reading(10)
        bench.own_turn_on_measured()
        assert bench.jumps == [(AREA, 80.0)]

    def test_a_change_older_than_the_stability_window_does_not_count(self):
        bench = Bench()
        bench.reading(500)
        bench.advance(1)
        bench.reading(10)
        bench.advance(LIGHT_JUMP_STABLE_SECONDS)
        bench.own_turn_on_measured()
        assert bench.jumps == [(AREA, 80.0)]


class TestLightGroups:
    def test_linus_dashboard_group_following_its_members(self):
        """Brain turns the members on; the group follows with a fresh Context."""
        bench = Bench(group=True).ready()
        context = bench.own_context()
        bench.turn(LAMP, "on", context)
        bench.turn(SPOT, "on", context)
        bench.advance(0.1)
        bench.turn(GROUP, "on", Context())
        bench.advance(3)
        bench.reading(150)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == [(AREA, 140.0)]

    def test_home_assistant_group_written_before_its_member(self):
        """A HA group writes its state, with Brain's Context, before the member."""
        bench = Bench(group=True).ready()
        context = bench.own_context()
        bench.turn(GROUP, "on", context)
        bench.turn(LAMP, "on", context)
        bench.advance(3)
        bench.reading(90)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == [(AREA, 80.0)]

    def test_a_group_already_on_alone_does_not_refuse(self):
        """Only its members say whether a light of the area was on."""
        bench = Bench(group=True).ready()
        bench.states[GROUP] = State(GROUP, "on", GROUP_ATTRS)
        bench.own_turn_on_measured()
        assert bench.jumps == [(AREA, 80.0)]

    def test_a_group_turned_on_by_a_user_cancels_the_measure(self):
        """The user's members carry the user's Context: they cancel it."""
        bench = Bench(lights=(LAMP, SPOT, "light.salon_wall"), group=True).ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.advance(LIGHT_JUMP_GROUP_SECONDS + 1)
        user = Context(user_id="user-1")
        bench.turn(GROUP, "on", user)
        bench.turn("light.salon_wall", "on", user)
        bench.reading(300)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.cancelled == 1

    def test_a_group_turned_on_by_a_user_gives_no_measure(self):
        bench = Bench(group=True).ready()
        user = Context(user_id="user-1")
        bench.turn(GROUP, "on", user)
        bench.turn(LAMP, "on", user)
        bench.reading(90)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.timers == []


class TestNaturalLight:
    def test_a_single_step_in_the_window_is_not_stable(self):
        """10 lx in force, 130 lx 1 s before the turn-on: not stable."""
        bench = Bench()
        bench.reading(10)
        bench.advance(200)
        bench.reading(130)
        bench.advance(1)
        bench.own_turn_on_measured(after=220)
        assert bench.jumps == []

    def test_a_first_reading_in_the_window_is_not_stable(self):
        """The value before it is unknown."""
        bench = Bench()
        bench.advance(LIGHT_JUMP_STABLE_SECONDS)
        bench.reading(10)
        bench.own_turn_on_measured()
        assert bench.jumps == []

    def test_the_reading_in_force_when_the_window_began_counts(self):
        """Pruned readings keep it: 10 lx then nothing for long, then a turn-on."""
        bench = Bench()
        bench.reading(500)
        bench.advance(1)
        bench.reading(10)
        bench.advance(3 * LIGHT_JUMP_STABLE_SECONDS)
        bench.reading(12)
        bench.advance(1)
        bench.own_turn_on_measured(after=92)
        assert bench.jumps == [(AREA, 80.0)]


class TestNoMeasure:
    @pytest.mark.parametrize(
        "context",
        [Context(user_id="user-1"), Context(parent_id=Context().id), Context(), None],
        ids=["user", "foreign_parent", "unknown", "none"],
    )
    def test_a_turn_on_not_caused_by_linus(self, context):
        bench = Bench().ready()
        bench.turn(LAMP, "on", context)
        bench.reading(90)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.timers == []

    def test_a_lux_jump_alone(self):
        bench = Bench().ready()
        bench.reading(300)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.timers == []

    def test_another_light_already_on(self):
        bench = Bench().ready()
        bench.states[SPOT] = State(SPOT, "on")
        bench.own_turn_on_measured()
        assert bench.jumps == []

    def test_natural_light_not_stable(self):
        bench = Bench()
        bench.reading(10)
        bench.advance(LIGHT_JUMP_STABLE_SECONDS)
        bench.reading(10 + LIGHT_JUMP_STABLE_TOLERANCE_LUX + 1)
        bench.advance(1)
        bench.reading(10)
        bench.own_turn_on_measured()
        assert bench.jumps == []

    def test_listening_for_too_short_a_time(self):
        bench = Bench()
        bench.advance(LIGHT_JUMP_STABLE_SECONDS - 1)
        bench.own_turn_on_measured()
        assert bench.jumps == []

    def test_no_reading_after_the_turn_on(self):
        bench = Bench().ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []

    @pytest.mark.parametrize("after", [10.0, 4.0], ids=["equal", "lower"])
    def test_no_jump(self, after):
        bench = Bench().ready()
        bench.own_turn_on_measured(after=after)
        assert bench.jumps == []

    def test_no_illuminance_sensor(self):
        bench = Bench().ready()
        bench.lux = None
        bench.own_turn_on_measured()
        assert bench.jumps == []

    def test_from_an_unknown_previous_state(self):
        bench = Bench().ready()
        new = State(LAMP, "on")
        bench.meter.light_changed(LAMP, AREA, new, None, bench.own_context())
        bench.reading(90)
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []

    @pytest.mark.parametrize(
        "change",
        ["own_turn_off", "user_turn_on_of_another", "own_turn_on_too_late"],
    )
    def test_another_light_change_during_the_window(self, change):
        bench = Bench().ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.advance(LIGHT_JUMP_GROUP_SECONDS + 1)
        bench.reading(90)
        if change == "own_turn_off":
            bench.turn(LAMP, "off", bench.own_context())
        elif change == "user_turn_on_of_another":
            bench.turn(SPOT, "on", Context(user_id="user-1"))
        else:
            bench.turn(SPOT, "on", bench.own_context())
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.cancelled == 1
        assert bench.timers == []

    def test_shutdown_cancels_the_measure(self):
        bench = Bench().ready()
        bench.turn(LAMP, "on", bench.own_context())
        bench.reading(90)
        bench.meter.shutdown()
        bench.advance(LIGHT_JUMP_WINDOW_SECONDS)
        assert bench.jumps == []
        assert bench.cancelled == 1


class TestCloudRecorder:
    def _recorder(self, consent=True, instance="inst-1", answer=None):
        client = MagicMock()
        client.record_light_jump = AsyncMock(return_value=answer)
        insights = MagicMock()
        insights.async_reload = AsyncMock(return_value=True)
        record = cloud_recorder(consent, lambda: instance, client, insights)
        return record, client, insights

    async def test_sends_the_area_and_the_jump_only(self):
        record, client, insights = self._recorder(
            answer={"samples": 2, "margin_lux": None}
        )
        await record(AREA, 80.0)
        client.record_light_jump.assert_awaited_once_with(AREA, 80.0)
        insights.async_reload.assert_not_awaited()

    async def test_reloads_the_insights_when_a_margin_is_learned(self):
        record, _, insights = self._recorder(answer={"samples": 5, "margin_lux": 125.0})
        await record(AREA, 80.0)
        insights.async_reload.assert_awaited_once_with("inst-1")

    @pytest.mark.parametrize(
        ("consent", "instance"),
        [(False, "inst-1"), (True, None)],
        ids=["no_consent", "no_instance"],
    )
    async def test_sends_nothing(self, consent, instance):
        record, client, insights = self._recorder(consent, instance)
        await record(AREA, 80.0)
        client.record_light_jump.assert_not_awaited()
        insights.async_reload.assert_not_awaited()

    async def test_cloud_unreachable_drops_the_jump(self):
        record, client, insights = self._recorder(answer=None)
        await record(AREA, 80.0)
        client.record_light_jump.assert_awaited_once()
        insights.async_reload.assert_not_awaited()


# ---------------------------------------------------------------------------
# Through the real event bus
# ---------------------------------------------------------------------------


def _serve_light_jumps(cloud: Any, margin: float | None) -> list[Any]:
    """Answer rpc/record_light_jump; serve the learned margin once answered."""
    bodies: list[Any] = []
    route = cloud._route
    learned: list[dict[str, Any]] = []

    def _route(verb: str, path: str, body: Any):
        if verb == "POST" and path == "rpc/record_light_jump":
            bodies.append(body)
            if margin is not None:
                learned[:] = [
                    {
                        "id": "insight-margin",
                        "instance_id": dm.INSTANCE_ID,
                        "area_id": dm.AREA_ID,
                        "insight_type": "bright_margin_lux",
                        "value": {"margin_lux": margin},
                        "confidence": 0.25,
                        "metadata": {},
                        "updated_at": "2026-12-23T00:00:00+00:00",
                    }
                ]
            return dm._FakeResponse(200, {"samples": 5, "margin_lux": margin})
        if verb == "GET" and path == "area_insights":
            return dm._FakeResponse(200, [cloud.insight_row(), *learned])
        return route(verb, path, body)

    cloud._route = _route
    return bodies


def _learned_margin_row(margin: float) -> dict[str, Any]:
    return {
        "id": "insight-margin",
        "instance_id": dm.INSTANCE_ID,
        "area_id": dm.AREA_ID,
        "insight_type": "bright_margin_lux",
        "value": {"margin_lux": margin},
        "confidence": 0.25,
        "metadata": {},
        "updated_at": "2026-12-23T00:00:00+00:00",
    }


def _serve_learned_margin(cloud: Any, margin: float) -> None:
    """The area has already learned its margin: area_insights serves it."""
    route = cloud._route

    def _route(verb: str, path: str, body: Any):
        if verb == "GET" and path == "area_insights" and cloud.mode == "ok":
            return dm._FakeResponse(
                200, [cloud.insight_row(), _learned_margin_row(margin)]
            )
        return route(verb, path, body)

    cloud._route = _route


def _lux(hass, value: float) -> None:
    hass.states.async_set(
        dm.LUX_ID,
        str(value),
        {"device_class": "illuminance", "unit_of_measurement": "lx"},
    )


async def _settle_engine(hass) -> None:
    """Let the rule engine's debounce and exit tasks (asyncio.sleep) run."""
    for _ in range(5):
        await asyncio.sleep(0)
        await hass.async_block_till_done()


async def _turn_on_and_measure(hass, freezer, context: Context) -> None:
    await dm._advance(hass, freezer, LIGHT_JUMP_STABLE_SECONDS)
    hass.states.async_set(dm.LIGHT_ID, "on", context=context)
    await hass.async_block_till_done()
    await dm._advance(hass, freezer, 3)
    hass.states.async_set(
        dm.LUX_ID, "85", {"device_class": "illuminance", "unit_of_measurement": "lx"}
    )
    await hass.async_block_till_done()
    await dm._advance(hass, freezer, LIGHT_JUMP_WINDOW_SECONDS)


class TestThroughTheEventBus:
    async def test_own_turn_on_teaches_the_area_its_margin(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        bodies = _serve_light_jumps(fake_cloud, margin=100.0)
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        area_manager = data["area_manager"]
        assert area_manager.get_bright_margin(dm.AREA_ID) == (130.0, "app")

        own = data["rule_engine"].action_executor._new_context()
        await _turn_on_and_measure(degraded_hass, freezer, own)

        assert bodies == [{"p_area_id": dm.AREA_ID, "p_jump_lux": 80.0}]
        assert area_manager.get_bright_margin(dm.AREA_ID) == (100.0, "learned")
        state = area_manager.get_area_environmental_state(dm.AREA_ID)
        assert state["bright_threshold"] == state["dark_threshold"] + 100.0
        assert state["bright_margin_source"] == "learned"
        assert_no_unexpected_errors()

    async def test_a_users_turn_on_sends_nothing(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        bodies = _serve_light_jumps(fake_cloud, margin=100.0)
        assert await setup_entry("ok") is True

        await _turn_on_and_measure(degraded_hass, freezer, Context(user_id=dm.USER_ID))

        assert bodies == []
        assert_no_unexpected_errors()

    async def test_without_consent_there_is_no_meter(
        self, degraded_hass, fake_cloud, assert_no_unexpected_errors
    ):
        entry = dm._register_entry(degraded_hass, {CONF_CONTRACT_ACCEPTED: False})
        with patch.object(
            dm._integration_module("utils.supabase_client"),
            "async_get_clientsession",
            return_value=fake_cloud,
        ):
            assert await degraded_hass.config_entries.async_setup(entry.entry_id)
        await degraded_hass.async_block_till_done()
        data = dm._entry_data(degraded_hass, entry)

        assert data["event_listener"].light_jump_meter is None
        assert data["area_manager"].learned_margin_instance is None
        assert await degraded_hass.config_entries.async_unload(entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert_no_unexpected_errors()

    async def test_an_area_group_following_its_member_lets_the_measure_through(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        """Linus Dashboard's group of the area follows with a fresh Context."""
        bodies = _serve_light_jumps(fake_cloud, margin=None)
        group_id = "light.salon_group"
        entity_reg = er.async_get(degraded_hass)
        group = entity_reg.async_get_or_create(
            "light", "test", "group", suggested_object_id="salon_group"
        )
        entity_reg.async_update_entity(group.entity_id, area_id=dm.AREA_ID)
        degraded_hass.states.async_set(group_id, "off", {"entity_id": [dm.LIGHT_ID]})
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        assert group_id in data["area_manager"].get_area_entities(
            dm.AREA_ID, domain="light"
        )
        own = data["rule_engine"].action_executor._new_context()

        await dm._advance(degraded_hass, freezer, LIGHT_JUMP_STABLE_SECONDS)
        degraded_hass.states.async_set(dm.LIGHT_ID, "on", context=own)
        await degraded_hass.async_block_till_done()
        degraded_hass.states.async_set(
            group_id, "on", {"entity_id": [dm.LIGHT_ID]}, context=Context()
        )
        await degraded_hass.async_block_till_done()
        await dm._advance(degraded_hass, freezer, 3)
        degraded_hass.states.async_set(
            dm.LUX_ID,
            "85",
            {"device_class": "illuminance", "unit_of_measurement": "lx"},
        )
        await degraded_hass.async_block_till_done()
        await dm._advance(degraded_hass, freezer, LIGHT_JUMP_WINDOW_SECONDS)

        assert bodies == [{"p_area_id": dm.AREA_ID, "p_jump_lux": 80.0}]
        assert_no_unexpected_errors()


class TestLearnedMarginReplayed:
    """Acceptance criterion 4, through the real rule engine and AreaManager."""

    @pytest.fixture
    def instant_engine(self, monkeypatch):
        """No debounce, no exit delay: an exit the engine schedules runs at once.

        The delay itself (the app's exit_delay_seconds, 300 s) is TK-955's,
        covered by test_environmental_triggers; here a brightness exit that
        should not happen would show at once.
        """
        for name in RULE_ENGINE_MODULES:
            module = importlib.import_module(name)
            monkeypatch.setattr(module, "DEBOUNCE_SECONDS", 0)
            monkeypatch.setattr(
                module.lighting_settings, "exit_delay_seconds", lambda app, d: 0.0
            )

    async def test_lamps_alone_never_turn_off_daylight_does(
        self,
        instant_engine,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        # Threshold 20 lx: the app's limit is 150 lx, the learned one 220 lx;
        # daytime, so only the sensor decides
        _serve_learned_margin(fake_cloud, 200.0)
        degraded_hass.states.async_set("sun.sun", "above_horizon", {"elevation": 30.0})
        assert await setup_entry("ok") is True
        area_manager = dm._entry_data(degraded_hass, config_entry)["area_manager"]
        assert area_manager.get_bright_margin(dm.AREA_ID) == (200.0, "learned")
        turn_on = dm.async_mock_service(degraded_hass, "light", "turn_on")
        turn_off = dm.async_mock_service(degraded_hass, "light", "turn_off")
        await dm._turn_feature(degraded_hass, True)
        turn_on.clear()

        degraded_hass.states.async_set(dm.MOTION_ID, "on", {"device_class": "motion"})
        await degraded_hass.async_block_till_done()
        assert turn_on, "the dark area was not lit"
        degraded_hass.states.async_set(dm.LIGHT_ID, "on")
        await degraded_hass.async_block_till_done()
        # The turn-off of the empty area when the switch was turned on
        turn_off.clear()

        # The lamps light the sensor to 180 lx: above 150, below 220
        _lux(degraded_hass, 180)
        await degraded_hass.async_block_till_done()
        await _settle_engine(degraded_hass)
        state = area_manager.get_area_environmental_state(dm.AREA_ID)
        assert state["bright_threshold"] == 220.0
        assert state["is_dark"] is True
        assert turn_off == []

        # Daylight above the learned limit: turned off once the exit delay ends
        _lux(degraded_hass, 400)
        await degraded_hass.async_block_till_done()
        await _settle_engine(degraded_hass)
        assert turn_off, "daylight above the learned limit did not turn off"
        assert dm.LIGHT_ID in turn_off[0].data["entity_id"]
        assert_no_unexpected_errors()


class TestLearnedMarginWithoutTheCloud:
    pytestmark = pytest.mark.parametrize("failure_mode", dm.FAILURE_MODES)

    async def test_survives_an_outage_and_a_restart(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        failure_mode,
    ):
        _serve_learned_margin(fake_cloud, 100.0)
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        assert data["area_manager"].get_bright_margin(dm.AREA_ID) == (
            100.0,
            "learned",
        )

        fake_cloud.mode = failure_mode
        await dm._advance(degraded_hass, freezer, dm.RECOVERY_PROBE_INTERVAL)
        assert fake_cloud.count(failure_mode) >= 1
        assert await data["insights_manager"].async_reload(dm.INSTANCE_ID) is False
        assert data["area_manager"].get_bright_margin(dm.AREA_ID) == (
            100.0,
            "learned",
        )

        assert await degraded_hass.config_entries.async_unload(config_entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert await setup_entry(failure_mode) is True
        restarted = dm._entry_data(degraded_hass, config_entry)["area_manager"]
        assert restarted.get_bright_margin(dm.AREA_ID) == (100.0, "learned")
        assert_no_unexpected_errors()


class TestIlluminanceRouting:
    async def test_every_illuminance_reading_reaches_the_meter_only(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """Two lux readings in the debounce interval both reach it; motion does not."""
        assert await setup_entry("ok") is True
        meter = dm._entry_data(degraded_hass, config_entry)[
            "event_listener"
        ].light_jump_meter
        reached: list[str] = []
        with patch.object(meter, "illuminance_changed", side_effect=reached.append):
            for lux in ("40", "41"):
                degraded_hass.states.async_set(
                    dm.LUX_ID,
                    lux,
                    {"device_class": "illuminance", "unit_of_measurement": "lx"},
                )
                await degraded_hass.async_block_till_done()
            degraded_hass.states.async_set(
                dm.MOTION_ID, "on", {"device_class": "motion"}
            )
            await degraded_hass.async_block_till_done()

        assert reached == [dm.AREA_ID, dm.AREA_ID]
        assert_no_unexpected_errors()
