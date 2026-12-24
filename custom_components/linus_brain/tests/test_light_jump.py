"""
Lux jump of Linus Brain's own turn-ons (issue #50, step 2, TK-956), and the
margin learned from it per area, locally (TK-990).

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
- The margin of a list of jumps equals the withdrawn cloud rule
  (percentile_cont(0.5), * 1.25 rounded up to 0.1 lx in numeric, from 5 jumps,
  the last 20 only), the even-count trap 50.1 / 50.7 -> 63.0 included
- The store keeps each area's last 20 jumps in Home Assistant, drops invalid
  entries, survives a corrupt file, and LocalStorage keeps its default key
- With a learned margin, replayed through the real rule engine: the lamps
  alone (above the app's limit, below the learned one) never turn the lights
  off; daylight above the learned limit does, after the exit delay
- A learned margin survives an unreachable cloud and a restart (timeout,
  HTTP 503), without error logs
- The integration, through the real event bus, with the trust contract
  accepted or refused: own turn-ons teach the area its margin and nothing of
  it reaches the cloud (no light_jump path, no p_jump_lux body); a user's
  turn-on keeps nothing; a cloud still serving an insight bright_margin_lux is
  never read for it; no module of the component calls record_light_jump
"""

import asyncio
import importlib
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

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
from ..utils.light_jump import (
    LIGHT_JUMPS_STORAGE_KEY,
    LightJumpMeter,
    LightJumpStore,
    margin_from_jumps,
)
from ..utils.local_storage import STORAGE_KEY, LocalStorage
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


# The withdrawn cloud rule's values (tests/db_bench/light_jumps_cycle.expected)
MARGIN_CASES = [
    pytest.param([100, 120, 80, 110], None, id="4-jumps-default"),
    pytest.param([100, 120, 80, 110, 90], 125.0, id="5-jumps"),
    pytest.param([100, 120, 80, 110, 90] + [10] * 17, 12.5, id="22-jumps-last-20"),
    pytest.param([50.1] * 3 + [50.7] * 3, 63.0, id="even-count-trap"),
    pytest.param([10, 20, 30, 40, 50, 60], 43.8, id="even-count-mean"),
]


class TestMarginFromJumps:
    @pytest.mark.parametrize(("jumps", "margin"), MARGIN_CASES)
    def test_equals_the_cloud_rule(self, jumps, margin):
        assert margin_from_jumps(jumps) == margin

    def test_the_trap_is_real(self):
        """A float computation gives 63.1 where the SQL rule gives 63.0."""
        median = 50.1 + 0.5 * (50.7 - 50.1)
        assert math.ceil(median * 1.25 * 10) / 10 == 63.1
        assert margin_from_jumps([50.1] * 3 + [50.7] * 3) == 63.0

    def test_even_count_median_is_the_mean_of_the_middle_values(self):
        # median (30 + 40) / 2 = 35 -> 43.75 -> 43.8, never 37.5 nor 50
        assert margin_from_jumps([60, 10, 50, 20, 40, 30]) == 43.8

    def test_only_the_last_20_count(self):
        assert margin_from_jumps([1000] * 30 + [10] * 20) == 12.5


def _stored(area: str, jumps: list[Any]) -> dict[str, Any]:
    """The .storage entry of the jumps, as LocalStorage writes it."""
    return {
        "version": 1,
        "key": LIGHT_JUMPS_STORAGE_KEY,
        "data": {"version": 1, "rules": {area: {"jumps": jumps}}},
    }


class TestLocalStorageKey:
    async def test_default_key_is_still_the_rules(self, hass, hass_storage):
        local = LocalStorage(hass)
        assert await local.async_save({"salon": {"conditions": []}})
        assert STORAGE_KEY == "linus_brain.rules"
        assert hass_storage[STORAGE_KEY]["data"]["rules"] == {
            "salon": {"conditions": []}
        }
        assert await LocalStorage(hass).async_load() == {"salon": {"conditions": []}}

    async def test_two_keys_do_not_see_each_other(self, hass, hass_storage):
        rules = LocalStorage(hass)
        jumps = LocalStorage(hass, storage_key=LIGHT_JUMPS_STORAGE_KEY)
        assert await rules.async_save({"salon": {"conditions": []}})
        assert await jumps.async_save({"salon": {"jumps": [80.0]}})

        assert await LocalStorage(hass).async_load() == {"salon": {"conditions": []}}
        assert await LocalStorage(
            hass, storage_key=LIGHT_JUMPS_STORAGE_KEY
        ).async_load() == {"salon": {"jumps": [80.0]}}


class TestLightJumpStore:
    async def test_keeps_the_last_20_and_saves_them(self, hass, hass_storage):
        store = LightJumpStore(hass)
        await store.async_load()
        for jump in [100.0] * 5 + [10.0] * 20:
            store.add(AREA, jump)
        await hass.async_block_till_done()

        assert store.jumps(AREA) == [10.0] * 20
        assert store.margin(AREA) == 12.5
        saved = hass_storage[LIGHT_JUMPS_STORAGE_KEY]["data"]["rules"]
        assert saved == {AREA: {"jumps": [10.0] * 20}}

    async def test_reloaded_from_storage(self, hass, hass_storage):
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = _stored(AREA, [100, 120, 80, 110, 90])
        store = LightJumpStore(hass)
        await store.async_load()
        assert store.margin(AREA) == 125.0
        assert store.margin("cuisine") is None

    async def test_invalid_entries_are_dropped(self, hass, hass_storage):
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = {
            "version": 1,
            "key": LIGHT_JUMPS_STORAGE_KEY,
            "data": {
                "version": 1,
                "rules": {
                    AREA: {
                        "jumps": [
                            80,
                            0,
                            -5,
                            1_000_000,
                            float("nan"),
                            float("inf"),
                            "80",
                            True,
                            None,
                            80.5,
                        ]
                    },
                    "cuisine": {"jumps": "80"},
                    "bureau": [80, 80],
                },
            },
        }
        store = LightJumpStore(hass)
        await store.async_load()
        assert store.jumps(AREA) == [80.0, 80.5]
        assert store.jumps("cuisine") == []
        assert store.jumps("bureau") == []

    @pytest.mark.parametrize("rules", [[1, 2], "corrupt", 42])
    async def test_rules_not_a_mapping_give_nothing(self, hass, hass_storage, rules):
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = {
            "version": 1,
            "key": LIGHT_JUMPS_STORAGE_KEY,
            "data": {"version": 1, "rules": rules},
        }
        store = LightJumpStore(hass)
        await store.async_load()
        assert store.jumps(AREA) == []
        assert store.margin(AREA) is None

    async def test_corrupt_file_gives_an_empty_store(self, hass, hass_storage):
        """An unreadable data object: LocalStorage gives nothing, no exception."""
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = {
            "version": 1,
            "key": LIGHT_JUMPS_STORAGE_KEY,
            "data": ["not", "a", "mapping"],
        }
        store = LightJumpStore(hass)
        await store.async_load()
        assert store.margin(AREA) is None
        store.add(AREA, 80.0)
        await hass.async_block_till_done()
        assert store.jumps(AREA) == [80.0]

    @pytest.mark.parametrize("jump", [0, -1, 1_000_000, float("nan"), float("inf")])
    async def test_an_invalid_jump_is_not_kept(self, hass, hass_storage, jump):
        store = LightJumpStore(hass)
        await store.async_load()
        store.add(AREA, jump)
        await hass.async_block_till_done()
        assert store.jumps(AREA) == []
        assert LIGHT_JUMPS_STORAGE_KEY not in hass_storage


class TestNothingCallsTheCloud:
    def test_no_module_calls_record_light_jump(self):
        """Static guard: no .py of the component outside tests/ names it."""
        root = Path(__file__).resolve().parent.parent
        offenders = [
            str(path.relative_to(root))
            for path in root.rglob("*.py")
            if "tests" not in path.relative_to(root).parts
            and "record_light_jump" in path.read_text(encoding="utf-8")
        ]
        assert offenders == []


def _normalized(text: str) -> str:
    """Spaces and line breaks reduced: a sentence may be cut across two lines."""
    return " ".join(text.split())


class TestPromise:
    """PROMESSE.md / PROMISE.md say the margin is computed locally (TK-990)."""

    COMPONENT = Path(__file__).resolve().parent.parent
    OLD = {
        "PROMESSE.md": "la hausse et l'identifiant de la zone partent au cloud Linus,"
        " qui calcule la marge",
        "PROMISE.md": "the rise and the area id go to the Linus cloud, which computes"
        " the margin",
    }
    NEW = {
        "PROMESSE.md": "Cette marge est calculée sur place par Linus Brain : les hausses"
        " restent dans votre Home Assistant, rien ne part au cloud pour elle,"
        " contrat de confiance accepté ou non.",
        "PROMISE.md": "This margin is computed locally by Linus Brain: the rises stay in"
        " your Home Assistant, nothing goes to the cloud for it, whether the trust"
        " contract is accepted or not.",
    }
    FALLBACK = {
        "PROMESSE.md": "la marge reste celle de l'app d'éclairage, 130 lx sans réglage.",
        "PROMISE.md": "the margin stays the lighting app's, 130 lx without a setting.",
    }

    @pytest.mark.parametrize("name", ["PROMESSE.md", "PROMISE.md"])
    def test_says_the_margin_is_computed_locally(self, name):
        text = _normalized((self.COMPONENT / name).read_text(encoding="utf-8"))
        assert self.NEW[name] in text
        assert self.FALLBACK[name] in text

    @pytest.mark.parametrize("old", list(OLD.values()), ids=list(OLD))
    def test_no_text_says_the_rise_goes_to_the_cloud(self, old):
        for path in self.COMPONENT.rglob("*.md"):
            text = _normalized(path.read_text(encoding="utf-8"))
            assert old not in text, path

    @pytest.mark.parametrize(
        "bullet",
        [
            "(area id, value in lux)",
            "(identifiant de la pièce, valeur en lux)",
            "brightness rise measured",
            "écart de luminosité mesuré",
        ],
    )
    def test_the_consent_summary_lists_no_rise(self, bullet):
        """The config flow's summary of what goes to the cloud (TK-990)."""
        for path in (self.COMPONENT / "translations").glob("*.json"):
            assert bullet not in path.read_text(encoding="utf-8"), path


# ---------------------------------------------------------------------------
# Through the real event bus
# ---------------------------------------------------------------------------


def _record_requests(cloud: Any) -> list[tuple[str, str, Any]]:
    """Note every request the fake cloud routes: (verb, path, body)."""
    requests: list[tuple[str, str, Any]] = []
    route = cloud._route

    def _route(verb: str, path: str, body: Any):
        requests.append((verb, path, body))
        return route(verb, path, body)

    cloud._route = _route
    return requests


def _assert_no_light_jump_sent(cloud: Any, requests: list[tuple[str, str, Any]]):
    """No path naming light_jump, no body carrying p_jump_lux reached the cloud."""
    assert not [e for e in cloud.journal if "light_jump" in e["path"]]
    assert not [r for r in requests if "light_jump" in r[1]]
    assert not [r for r in requests if "p_jump_lux" in repr(r[2])]


def _serve_learned_margin(cloud: Any, margin: float) -> None:
    """A cloud still serving the area insight bright_margin_lux (TK-956)."""
    route = cloud._route

    def _route(verb: str, path: str, body: Any):
        if verb == "GET" and path == "area_insights" and cloud.mode == "ok":
            return dm._FakeResponse(
                200,
                [
                    cloud.insight_row(),
                    {
                        "id": "insight-margin",
                        "instance_id": dm.INSTANCE_ID,
                        "area_id": dm.AREA_ID,
                        "insight_type": "bright_margin_lux",
                        "value": {"margin_lux": margin},
                        "confidence": 0.25,
                        "metadata": {},
                        "updated_at": "2026-12-23T00:00:00+00:00",
                    },
                ],
            )
        return route(verb, path, body)

    cloud._route = _route


def _jump_store(hass, entry) -> LightJumpStore:
    """The entry's store, through the area manager's learned_margin."""
    learned_margin = dm._entry_data(hass, entry)["area_manager"].learned_margin
    store = learned_margin.__self__
    # The loaded integration is another copy of the module (see degraded_hass):
    # compare by name, not by class
    assert type(store).__name__ == LightJumpStore.__name__
    return store


def _activity_attributes(hass) -> dict[str, Any]:
    """The attributes of the area's activity sensor (it shows the margin)."""
    states = [
        state
        for state in hass.states.async_all("sensor")
        if "bright_margin_source" in state.attributes
    ]
    assert len(states) == 1, [s.entity_id for s in states]
    return dict(states[0].attributes)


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


async def _turn_off_and_settle(hass) -> None:
    """Every light off and the room back to 5 lx, as before a measure."""
    hass.states.async_set(dm.LIGHT_ID, "off")
    await hass.async_block_till_done()
    _lux(hass, 5)
    await hass.async_block_till_done()


async def _setup_with_consent(hass, fake_cloud, consent: bool):
    """Set an entry up with the trust contract accepted or refused."""
    entry = dm._register_entry(hass, {CONF_CONTRACT_ACCEPTED: consent})
    with patch.object(
        dm._integration_module("utils.supabase_client"),
        "async_get_clientsession",
        return_value=fake_cloud,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


class TestThroughTheEventBus:
    @pytest.mark.parametrize("consent", [True, False], ids=["consent", "no_consent"])
    async def test_own_turn_ons_teach_the_area_its_margin_locally(
        self,
        degraded_hass,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        consent,
    ):
        requests = _record_requests(fake_cloud)
        entry = await _setup_with_consent(degraded_hass, fake_cloud, consent)
        data = dm._entry_data(degraded_hass, entry)
        area_manager = data["area_manager"]
        assert data["event_listener"].light_jump_meter is not None
        assert area_manager.get_bright_margin(dm.AREA_ID) == (130.0, "app")

        for count in range(1, 6):
            if count > 1:
                await _turn_off_and_settle(degraded_hass)
            own = data["rule_engine"].action_executor._new_context()
            await _turn_on_and_measure(degraded_hass, freezer, own)
            if count < 5:
                assert area_manager.get_bright_margin(dm.AREA_ID) == (130.0, "app")

        assert _jump_store(degraded_hass, entry).jumps(dm.AREA_ID) == [80.0] * 5
        assert area_manager.get_bright_margin(dm.AREA_ID) == (100.0, "learned")
        state = area_manager.get_area_environmental_state(dm.AREA_ID)
        assert state["bright_threshold"] == state["dark_threshold"] + 100.0
        assert state["bright_margin_source"] == "learned"
        _assert_no_light_jump_sent(fake_cloud, requests)
        if not consent:
            # Without the contract the client is disabled: no I/O at all
            assert fake_cloud.journal == []
        assert await degraded_hass.config_entries.async_unload(entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert_no_unexpected_errors()

    async def test_a_users_turn_on_keeps_nothing(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        requests = _record_requests(fake_cloud)
        assert await setup_entry("ok") is True

        await _turn_on_and_measure(degraded_hass, freezer, Context(user_id=dm.USER_ID))

        assert _jump_store(degraded_hass, config_entry).jumps(dm.AREA_ID) == []
        _assert_no_light_jump_sent(fake_cloud, requests)
        assert_no_unexpected_errors()

    async def test_a_margin_still_served_by_the_cloud_is_never_read(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        _serve_learned_margin(fake_cloud, 100.0)
        assert await setup_entry("ok") is True
        area_manager = dm._entry_data(degraded_hass, config_entry)["area_manager"]

        assert area_manager.get_bright_margin(dm.AREA_ID) == (130.0, "app")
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
        requests = _record_requests(fake_cloud)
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

        assert _jump_store(degraded_hass, config_entry).jumps(dm.AREA_ID) == [80.0]
        _assert_no_light_jump_sent(fake_cloud, requests)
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
        hass_storage,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
    ):
        # Threshold 20 lx: the app's limit is 150 lx, the learned one 220 lx
        # (5 jumps of 160 lx kept locally); daytime, so only the sensor decides
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = _stored(dm.AREA_ID, [160.0] * 5)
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
        hass_storage,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        failure_mode,
    ):
        hass_storage[LIGHT_JUMPS_STORAGE_KEY] = _stored(dm.AREA_ID, [80.0] * 5)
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


class TestLearnedMarginSurvivesARestart:
    async def test_same_margin_after_reloading_the_entry(
        self,
        degraded_hass,
        hass_storage,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        assert await setup_entry("ok") is True
        store = _jump_store(degraded_hass, config_entry)
        for jump in (100.0, 120.0, 80.0, 110.0, 90.0, 95.0):
            store.add(dm.AREA_ID, jump)
        await degraded_hass.async_block_till_done()
        area_manager = dm._entry_data(degraded_hass, config_entry)["area_manager"]
        before = area_manager.get_bright_margin(dm.AREA_ID)
        assert before == (121.9, "learned")
        assert hass_storage[LIGHT_JUMPS_STORAGE_KEY]["data"]["rules"][dm.AREA_ID] == {
            "jumps": [100.0, 120.0, 80.0, 110.0, 90.0, 95.0]
        }

        assert await degraded_hass.config_entries.async_unload(config_entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert await setup_entry("ok") is True

        restarted = dm._entry_data(degraded_hass, config_entry)["area_manager"]
        assert restarted.get_bright_margin(dm.AREA_ID) == before
        state = restarted.get_area_environmental_state(dm.AREA_ID)
        assert state["bright_margin_source"] == "learned"
        assert state["bright_margin_lux"] == 121.9
        attributes = _activity_attributes(degraded_hass)
        assert attributes["bright_margin_lux"] == 121.9
        assert attributes["bright_margin_source"] == "learned"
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
