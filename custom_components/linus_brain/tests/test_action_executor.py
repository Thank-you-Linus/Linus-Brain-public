"""Unit tests for ActionExecutor: brightness steps (#42) and own contexts (#49 prep)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import Context, State

from ..utils import action_executor
from ..utils.action_executor import ActionExecutor

DIMMABLE = "light.spot"
ONOFF = "light.evier"
GROUP = "light.all_lights"

STATES = {
    DIMMABLE: State(
        DIMMABLE, "on", {"supported_color_modes": ["brightness"], "brightness": 200}
    ),
    ONOFF: State(ONOFF, "on", {"supported_color_modes": ["onoff"]}),
    GROUP: State(
        GROUP,
        "on",
        {"supported_color_modes": ["brightness"], "entity_id": [DIMMABLE, ONOFF]},
    ),
}


@pytest.fixture
def hass():
    hass = MagicMock()
    hass.states.get = MagicMock(side_effect=STATES.get)
    hass.services.async_call = AsyncMock()
    return hass


def _executor(hass, resolved):
    resolver = MagicMock()
    resolver.resolve_entity = MagicMock(return_value=resolved)
    return ActionExecutor(hass, resolver)


def _action(data):
    return {
        "service": "light.turn_on",
        "domain": "light",
        "area": "current",
        "data": data,
    }


def _sent(hass):
    return hass.services.async_call.call_args.args[2]["entity_id"]


@pytest.mark.parametrize(
    "step", [{"brightness_step_pct": -10}, {"brightness_step": -25}]
)
async def test_negative_step_skips_onoff_light(hass, step):
    await _executor(hass, [DIMMABLE, ONOFF]).execute_actions([_action(step)], "area")

    assert _sent(hass) == [DIMMABLE]


async def test_negative_step_on_only_onoff_lights_calls_nothing(hass):
    assert await _executor(hass, [ONOFF]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize(
    "data", [{"brightness_step_pct": 10}, {"brightness_pct": 100}, {}]
)
async def test_other_turn_on_still_reaches_onoff_light(hass, data):
    await _executor(hass, [DIMMABLE, ONOFF]).execute_actions([_action(data)], "area")

    assert _sent(hass) == [DIMMABLE, ONOFF]


@pytest.mark.parametrize("container", [list, tuple, set, frozenset])
async def test_group_is_dropped_whatever_holds_its_members(hass, container):
    """Hue exposes its grouped_light members as a set, HA groups as a list."""
    states = {
        **STATES,
        GROUP: State(GROUP, "on", {"entity_id": container([DIMMABLE, ONOFF])}),
    }
    hass.states.get = MagicMock(side_effect=states.get)

    await _executor(hass, [DIMMABLE, ONOFF, GROUP]).execute_actions(
        [_action({"brightness_pct": 100})], "area"
    )

    assert _sent(hass) == [DIMMABLE, ONOFF]


async def test_group_is_kept_when_a_member_is_not_targeted(hass):
    await _executor(hass, [DIMMABLE, GROUP]).execute_actions(
        [_action({"brightness_pct": 100})], "area"
    )

    assert _sent(hass) == [DIMMABLE, GROUP]


async def test_explicit_entity_id_is_not_rewritten(hass):
    action = {
        "service": "light.turn_on",
        "entity_id": [DIMMABLE, GROUP],
        "data": {"brightness_pct": 100},
    }

    await _executor(hass, []).execute_actions([action], "area")

    assert _sent(hass) == [DIMMABLE, GROUP]


# --- TK-411: a negative step never turns a dimmable light off ------------------
#
# HA 2026.2.3 (light/__init__.py, async_handle_light_on_service) computes the new
# brightness from the current one (0 when off or unknown) and calls turn_off when
# it reaches 0. The dim must leave such a light alone instead.

WEAK = "light.weak"
OUTSIDE = "light.outside"
KEPT_GROUP = "light.kept_group"


def _light(light_id, brightness, state="on", members=None):
    attributes = {"supported_color_modes": ["brightness"]}
    if brightness is not None:
        attributes["brightness"] = brightness
    if members is not None:
        attributes["entity_id"] = members
    return State(light_id, state, attributes)


def _with(hass, *states):
    known = {**STATES, **{s.entity_id: s for s in states}}
    hass.states.get = MagicMock(side_effect=known.get)


@pytest.mark.parametrize(
    ("step", "brightness"),
    [
        ({"brightness_step_pct": -10}, 26),  # 10.2 % rounds to 10 %: HA turns it off
        ({"brightness_step_pct": -10}, 25),
        ({"brightness_step_pct": -10}, 1),
        ({"brightness_step": -25}, 25),
    ],
)
async def test_negative_step_spares_light_at_or_below_the_step(hass, step, brightness):
    _with(hass, _light(WEAK, brightness))

    assert await _executor(hass, [WEAK]).execute_actions([_action(step)], "area")

    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize(
    ("step", "brightness"),
    [({"brightness_step_pct": -10}, 27), ({"brightness_step": -25}, 26)],
)
async def test_negative_step_dims_light_just_above_the_step(hass, step, brightness):
    _with(hass, _light(WEAK, brightness))

    await _executor(hass, [WEAK]).execute_actions([_action(step)], "area")

    assert _sent(hass) == [WEAK]


async def test_negative_step_spares_light_of_unknown_brightness(hass):
    _with(hass, _light(WEAK, None))

    await _executor(hass, [DIMMABLE, WEAK]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    assert _sent(hass) == [DIMMABLE]


async def test_negative_step_with_every_light_at_floor_calls_nothing(hass):
    _with(hass, _light(WEAK, 20), _light(OUTSIDE, None))

    assert await _executor(hass, [WEAK, OUTSIDE, ONOFF]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("container", [list, tuple, set, frozenset])
async def test_kept_group_above_the_step_does_not_touch_a_weak_member(hass, container):
    """The group would send its average (150) back to the weak member: expand it."""
    _with(
        hass,
        _light(WEAK, 20),
        _light(OUTSIDE, 200),
        _light(KEPT_GROUP, 150, members=container([DIMMABLE, WEAK, OUTSIDE])),
    )

    await _executor(hass, [DIMMABLE, WEAK, KEPT_GROUP]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    assert _sent(hass) == [DIMMABLE, OUTSIDE]


@pytest.mark.parametrize("container", [list, tuple, set, frozenset])
async def test_kept_group_at_floor_is_expanded_not_turned_off(hass, container):
    """A weak average would turn every member off, on/off relay included.

    Hue exposes its grouped_light members as a set: expanded in sorted order.
    """
    _with(
        hass,
        _light(WEAK, 5),
        _light(OUTSIDE, 200),
        _light(KEPT_GROUP, 20, members=container([DIMMABLE, WEAK, ONOFF, OUTSIDE])),
    )

    await _executor(hass, [KEPT_GROUP]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    expected = [DIMMABLE, OUTSIDE]
    assert _sent(hass) == (expected if container in (list, tuple) else sorted(expected))


async def test_group_expansion_skips_off_and_onoff_members(hass):
    _with(
        hass,
        _light(WEAK, 200, state="off"),
        _light(KEPT_GROUP, 200, members=[DIMMABLE, WEAK, ONOFF, OUTSIDE]),
        _light(OUTSIDE, 200),
    )
    action = {
        **_action({"brightness_step_pct": -10}),
        "filter_entities_by_state": "on",
    }

    await _executor(hass, [KEPT_GROUP]).execute_actions([action], "area")

    assert _sent(hass) == [DIMMABLE, OUTSIDE]


async def test_group_expansion_handles_nested_and_cyclic_groups(hass):
    inner = "light.inner_group"
    _with(
        hass,
        _light(OUTSIDE, 200),
        _light(inner, 200, members=[OUTSIDE, KEPT_GROUP, DIMMABLE]),
        _light(KEPT_GROUP, 200, members=[DIMMABLE, inner]),
    )

    await _executor(hass, [KEPT_GROUP, DIMMABLE]).execute_actions(
        [_action({"brightness_step_pct": -10})], "area"
    )

    assert _sent(hass) == [DIMMABLE, OUTSIDE]


async def test_positive_step_keeps_the_group(hass):
    _with(hass, _light(KEPT_GROUP, 20, members=[DIMMABLE, OUTSIDE]))

    await _executor(hass, [DIMMABLE, KEPT_GROUP]).execute_actions(
        [_action({"brightness_step_pct": 10})], "area"
    )

    assert _sent(hass) == [DIMMABLE, KEPT_GROUP]


async def test_positive_step_ignores_the_floor(hass):
    _with(hass, _light(WEAK, 10))

    await _executor(hass, [WEAK]).execute_actions(
        [_action({"brightness_step_pct": 10})], "area"
    )

    assert _sent(hass) == [WEAK]


# --- Own contexts (preparation of #49, TK-942) --------------------------------


def _turn_off():
    return {"service": "light.turn_off", "domain": "light", "area": "current"}


async def test_each_service_call_carries_a_context_of_its_own(hass):
    executor = _executor(hass, [DIMMABLE])

    await executor.execute_actions([_turn_off()], "area")
    await executor.execute_actions([_turn_off()], "area")

    first, second = (
        c.kwargs["context"] for c in hass.services.async_call.call_args_list
    )
    assert isinstance(first, Context) and isinstance(second, Context)
    assert first.id != second.id
    assert first.user_id is None and first.parent_id is None
    assert executor.is_own_context(first) and executor.is_own_context(second)


async def test_a_change_caused_by_the_call_is_recognised_by_its_parent(hass):
    executor = _executor(hass, [DIMMABLE])
    await executor.execute_actions([_turn_off()], "area")
    own = hass.services.async_call.call_args.kwargs["context"]

    # A group fanning out to its members, or a script, passes it as parent
    assert executor.is_own_context(Context(parent_id=own.id))


@pytest.mark.parametrize(
    "context",
    [
        Context(user_id="user-1"),
        Context(parent_id=Context().id),
        Context(),
        None,
    ],
    ids=["user", "foreign_parent", "no_user_no_parent", "none"],
)
async def test_an_external_change_is_not_recognised(hass, context):
    executor = _executor(hass, [DIMMABLE])
    await executor.execute_actions([_turn_off()], "area")

    assert executor.is_own_context(context) is False


async def test_own_command_id_names_the_call_behind_a_change(hass):
    executor = _executor(hass, [DIMMABLE])
    await executor.execute_actions([_turn_off()], "area")
    await executor.execute_actions([_turn_off()], "area")
    first, second = (
        c.kwargs["context"] for c in hass.services.async_call.call_args_list
    )

    assert executor.own_command_id(first) == first.id
    assert executor.own_command_id(Context(parent_id=first.id)) == first.id
    assert executor.own_command_id(second) == second.id != first.id
    assert executor.own_command_id(Context(user_id="user-1")) is None
    assert executor.own_command_id(Context(parent_id=Context().id)) is None
    assert executor.own_command_id(None) is None


async def test_only_the_last_contexts_are_remembered(hass, monkeypatch):
    monkeypatch.setattr(action_executor, "OWN_CONTEXTS_MAX_ENTRIES", 2)
    executor = _executor(hass, [DIMMABLE])
    for _ in range(3):
        await executor.execute_actions([_turn_off()], "area")

    oldest, *latest = (
        c.kwargs["context"] for c in hass.services.async_call.call_args_list
    )
    assert executor.is_own_context(oldest) is False
    assert all(executor.is_own_context(c) for c in latest)
