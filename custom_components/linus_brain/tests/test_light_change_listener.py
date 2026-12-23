"""
Light state changes through the real event bus (#48, TK-942).

Before TK-942 the event listener dropped every light change: 'light' is not a
monitored domain, so the light branch after _should_process_entity was never
reached. These tests drive the real integration setup and the real Home
Assistant event bus (fixtures of test_degraded_mode.py): only the HTTP session
is faked.

Key responsibilities:
- A light change of an area reaches EventListener._async_light_changed with
  the event's Context (id, parent_id, user_id), whatever its origin: a user,
  a parent command only, or neither
- Negative cases: a light with no area, a non-light entity, an attribute-only
  change and a change to an invalid state never reach it
- A light change leaves the area activity, its pending timeout and the rule
  evaluations exactly as they were; with the automatic lighting switch on, a
  turn-off by someone else only suspends the area (#49, test_manual_light_off.py)
- The capture sends exactly the fields it defines, and nothing at all without
  consent
"""

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import CONF_CONTRACT_ACCEPTED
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
MOTION_ID = dm.MOTION_ID
LUX_ID = dm.LUX_ID
USER_ID = dm.USER_ID
ORPHAN_LIGHT_ID = "light.garage_lamp"

# Fields LightLearning.capture_light_action puts in the payload: the cloud
# receives these and nothing else
CAPTURED_FIELDS = {
    "instance_id",
    "area_id",
    "area",
    "action_type",
    "entity_id",
    "old_state",
    "new_state",
    "activity",
    "activity_duration",
    "presence_detected",
    "illuminance",
    "sun_elevation",
    "hour",
    "day_of_week",
    "is_manual",
    "context_id",
}


def _three_contexts() -> list[Context]:
    """A user change, a change caused by a parent command only, and neither."""
    return [
        Context(user_id=USER_ID),
        Context(parent_id=Context().id),
        Context(),
    ]


def _spy_light_hook(listener: Any) -> list[dict[str, Any]]:
    """Record every call of the listener's light hook, still running it."""
    calls: list[dict[str, Any]] = []
    original = listener._async_light_changed

    async def _spy(entity_id, area_id, new_state, old_state, context):
        calls.append(
            {
                "entity_id": entity_id,
                "area_id": area_id,
                "old": old_state.state if old_state else None,
                "new": new_state.state,
                "context": context,
            }
        )
        await original(entity_id, area_id, new_state, old_state, context)

    listener._async_light_changed = _spy
    return calls


async def _toggle_with(hass: HomeAssistant, contexts: list[Context]) -> list[str]:
    """Flip the light once per context; return the states it went through."""
    states = []
    for context in contexts:
        state = "off" if hass.states.get(LIGHT_ID).state == "on" else "on"
        hass.states.async_set(LIGHT_ID, state, context=context)
        await hass.async_block_till_done()
        states.append(state)
    return states


class TestLightChangesReachTheListener:
    """Each light change of an area reaches the hook with its whole Context."""

    async def test_three_origins_arrive_with_their_context(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """User, parent-only and context-less changes all reach the hook."""
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        calls = _spy_light_hook(data["event_listener"])

        contexts = _three_contexts()
        states = await _toggle_with(degraded_hass, contexts)

        assert [c["entity_id"] for c in calls] == [LIGHT_ID] * 3
        assert [c["area_id"] for c in calls] == [AREA_ID] * 3
        assert [c["new"] for c in calls] == states
        for call, context in zip(calls, contexts, strict=True):
            assert call["context"].id == context.id
            assert call["context"].parent_id == context.parent_id
            assert call["context"].user_id == context.user_id
        assert calls[0]["context"].user_id == USER_ID
        assert calls[1]["context"].parent_id is not None
        assert calls[1]["context"].user_id is None
        assert calls[2]["context"].parent_id is None
        assert calls[2]["context"].user_id is None
        assert_no_unexpected_errors()

    async def test_the_capture_receives_each_change(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """The hook hands the same Context to LightLearning, whatever the origin."""
        assert await setup_entry("ok") is True
        light_learning = dm._entry_data(degraded_hass, config_entry)["light_learning"]
        received: list[Context] = []
        original = light_learning.capture_light_action

        async def _spy(entity_id, new_state, old_state, context):
            received.append(context)
            await original(entity_id, new_state, old_state, context)

        with patch.object(light_learning, "capture_light_action", _spy):
            contexts = _three_contexts()
            await _toggle_with(degraded_hass, contexts)

        assert [c.id for c in received] == [c.id for c in contexts]
        assert_no_unexpected_errors()

    async def test_light_without_area_does_not_reach_the_hook(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """A light assigned to no area is outside what Linus Brain manages."""
        er.async_get(degraded_hass).async_get_or_create(
            "light", "test", "garage", suggested_object_id="garage_lamp"
        )
        degraded_hass.states.async_set(ORPHAN_LIGHT_ID, "off")
        assert await setup_entry("ok") is True
        calls = _spy_light_hook(
            dm._entry_data(degraded_hass, config_entry)["event_listener"]
        )

        for state in ("on", "off"):
            degraded_hass.states.async_set(
                ORPHAN_LIGHT_ID, state, context=Context(user_id=USER_ID)
            )
            await degraded_hass.async_block_till_done()

        assert calls == []
        assert fake_cloud.received_light_actions == []
        assert_no_unexpected_errors()

    async def test_non_light_entity_does_not_reach_the_hook(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """A sensor of the same area keeps its own path, never the light hook."""
        assert await setup_entry("ok") is True
        calls = _spy_light_hook(
            dm._entry_data(degraded_hass, config_entry)["event_listener"]
        )

        degraded_hass.states.async_set(
            LUX_ID,
            "7",
            {"device_class": "illuminance", "unit_of_measurement": "lx"},
            context=Context(user_id=USER_ID),
        )
        await degraded_hass.async_block_till_done()

        assert calls == []
        assert_no_unexpected_errors()

    async def test_attribute_change_and_invalid_state_do_not_reach_the_hook(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """Brightness alone, or a light going unavailable, is not a light change."""
        degraded_hass.states.async_set(LIGHT_ID, "on", {"brightness": 100})
        assert await setup_entry("ok") is True
        calls = _spy_light_hook(
            dm._entry_data(degraded_hass, config_entry)["event_listener"]
        )
        user = Context(user_id=USER_ID)

        degraded_hass.states.async_set(
            LIGHT_ID, "on", {"brightness": 200}, context=user
        )
        await degraded_hass.async_block_till_done()
        degraded_hass.states.async_set(LIGHT_ID, "unavailable", context=user)
        await degraded_hass.async_block_till_done()

        assert calls == []
        assert fake_cloud.received_light_actions == []
        assert_no_unexpected_errors()


class TestLightChangesLeaveTheAreaAlone:
    """A light change touches neither the activity, its timeout nor the rules."""

    @pytest.mark.parametrize(
        ("motions", "timeout_pending"),
        [(("on",), False), (("on", "off"), True)],
        ids=["motion_on", "motion_gone_timeout_pending"],
    )
    async def test_activity_timeout_and_rules_are_unchanged(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        freezer,
        assert_no_unexpected_errors,
        motions,
        timeout_pending,
    ):
        """Three light changes leave the activity, its timeout and the rules alone."""
        assert await setup_entry("ok") is True
        data = dm._entry_data(degraded_hass, config_entry)
        tracker = data["activity_tracker"]
        coordinator = data["coordinator"]
        rule_engine = data["rule_engine"]

        for motion in motions:
            degraded_hass.states.async_set(
                MOTION_ID, motion, {"device_class": "motion"}
            )
            await degraded_hass.async_block_till_done()
        # The motion change scheduled its rule evaluation with a plain
        # asyncio task, which async_block_till_done does not wait for
        for task in list(rule_engine._debounce_tasks.values()):
            await task
        assert tracker.get_activity(AREA_ID) != "empty"
        timeout_task = tracker._timeout_tasks.get(AREA_ID)
        assert (timeout_task is not None and not timeout_task.done()) is (
            timeout_pending
        )
        # Time passes: a re-evaluation would now stamp a new last_update
        freezer.tick(0.5)

        state_before = dict(tracker._area_states[AREA_ID])
        listener = data["event_listener"]

        def _debounce_state():
            return (
                dict(listener._last_update_times),
                dict(listener._debounce_manager._tasks),
                dict(rule_engine._debounce_tasks),
            )

        debounce_before = _debounce_state()
        area_updates: list[str] = []
        evaluations: list[str] = []
        light_calls: list[str] = []

        async def _no_area_update(area_id, *args, **kwargs):
            area_updates.append(area_id)

        async def _no_evaluation(area_id, *args, **kwargs):
            evaluations.append(area_id)

        def _record_light_call(event):
            if event.data.get("domain") == "light":
                light_calls.append(event.data["service"])

        unsubscribe = degraded_hass.bus.async_listen("call_service", _record_light_call)
        with (
            patch.object(coordinator, "async_send_area_update", _no_area_update),
            patch.object(rule_engine, "_async_evaluate_and_execute", _no_evaluation),
        ):
            await _toggle_with(degraded_hass, _three_contexts())
        unsubscribe()

        assert dict(tracker._area_states[AREA_ID]) == state_before
        assert tracker._timeout_tasks.get(AREA_ID) is timeout_task
        # No area debounce was armed: its deferred update would re-evaluate
        # the activity and the rules a few seconds after the manual change
        assert _debounce_state() == debounce_before
        if timeout_pending:
            assert not timeout_task.done()
        assert area_updates == []
        assert evaluations == []
        assert light_calls == []
        # The automatic lighting switch is off here: no suspension either (#49)
        assert rule_engine.area_manager.is_manual_off_suspended(AREA_ID) is False
        assert_no_unexpected_errors()


class TestCloudPayloadOfALightChange:
    """The capture's payload and the consent gate are unchanged."""

    async def test_consenting_home_sends_exactly_the_captured_fields(
        self,
        degraded_hass,
        config_entry,
        setup_entry,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """Only the user change is sent, with the capture's fields and no other."""
        assert await setup_entry("ok") is True

        await _toggle_with(degraded_hass, _three_contexts())

        sent = fake_cloud.received_light_actions
        assert len(sent) == 1
        assert set(sent[0]) == CAPTURED_FIELDS
        assert sent[0]["entity_id"] == LIGHT_ID
        assert sent[0]["is_manual"] is True
        assert sent[0]["instance_id"] == dm.INSTANCE_ID
        assert_no_unexpected_errors()

    async def test_home_without_consent_sends_nothing(
        self,
        degraded_hass,
        fake_cloud,
        assert_no_unexpected_errors,
    ):
        """No consent: none of the three changes is sent nor buffered."""
        entry = dm._register_entry(degraded_hass, {CONF_CONTRACT_ACCEPTED: False})
        with patch.object(
            dm._integration_module("utils.supabase_client"),
            "async_get_clientsession",
            return_value=fake_cloud,
        ):
            assert await degraded_hass.config_entries.async_setup(entry.entry_id)
        await degraded_hass.async_block_till_done()
        data = dm._entry_data(degraded_hass, entry)
        calls = _spy_light_hook(data["event_listener"])
        mark = len(fake_cloud.journal)

        await _toggle_with(degraded_hass, _three_contexts())

        assert len(calls) == 3
        assert fake_cloud.received_light_actions == []
        assert fake_cloud.journal[mark:] == []
        assert data["light_learning"].get_pending_count() == 0
        assert await degraded_hass.config_entries.async_unload(entry.entry_id)
        await degraded_hass.async_block_till_done()
        assert_no_unexpected_errors()
