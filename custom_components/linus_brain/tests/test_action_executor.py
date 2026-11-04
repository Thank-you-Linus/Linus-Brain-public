"""Unit tests for ActionExecutor: which lights a brightness step reaches (issue #42)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import State

from ..utils.action_executor import ActionExecutor

DIMMABLE = "light.spot"
ONOFF = "light.evier"
GROUP = "light.all_lights"

STATES = {
    DIMMABLE: State(DIMMABLE, "on", {"supported_color_modes": ["brightness"]}),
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
