import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from ..const import DEFAULT_AUTOLIGHT_APP, DOMAIN
from ..coordinator import LinusBrainCoordinator
from ..utils.activity_tracker import ActivityTracker
from ..utils.app_storage import AppStorage
from ..utils.condition_evaluator import ConditionEvaluator
from ..utils.event_listener import EventListener
from ..utils.rule_engine import COOLDOWN_SECONDS, RuleEngine


@pytest.fixture
def mock_coordinator():
    coordinator = MagicMock(spec=LinusBrainCoordinator)
    coordinator.async_send_area_update = AsyncMock()
    return coordinator


@pytest.fixture
def mock_app_storage_with_inactive():
    app_storage = MagicMock(spec=AppStorage)
    app_storage.get_activities.return_value = {
        "empty": {
            "activity_id": "empty",
            "activity_name": "No Activity",
            "description": "No presence detected in area",
            "detection_conditions": [],
            "duration_threshold_seconds": 0,
            "timeout_seconds": 0,
            "transition_to": None,
            "is_transition_state": False,
            "is_system": True,
        },
        "movement": {
            "activity_id": "movement",
            "activity_name": "Movement Detected",
            "description": "Short-term presence in area",
            "detection_conditions": [
                {
                    "condition": "state",
                    "domain": "binary_sensor",
                    "device_class": "motion",
                    "state": "on",
                }
            ],
            "duration_threshold_seconds": 0,
            "timeout_seconds": 0,
            "transition_to": "inactive",
            "is_transition_state": False,
            "is_system": True,
        },
        "inactive": {
            "activity_id": "inactive",
            "activity_name": "Inactive",
            "description": "Transition state after movement stops",
            "detection_conditions": [],
            "duration_threshold_seconds": 0,
            "timeout_seconds": 2,
            "transition_to": "empty",
            "is_transition_state": True,
            "is_system": True,
        },
    }
    return app_storage


@pytest.fixture
def mock_condition_evaluator():
    evaluator = MagicMock(spec=ConditionEvaluator)
    return evaluator


@pytest_asyncio.fixture
async def activity_tracker_with_inactive(
    hass, mock_app_storage_with_inactive, mock_condition_evaluator
):
    tracker = ActivityTracker(
        hass, mock_app_storage_with_inactive, mock_condition_evaluator
    )
    await tracker.async_initialize()
    yield tracker
    for task in tracker._timeout_tasks.values():
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_movement_transitions_to_inactive_immediately(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.1)

    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"
    mock_coordinator.async_send_area_update.assert_called_with(area_id)


@pytest.mark.asyncio
async def test_inactive_transitions_to_empty_after_timeout(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"

    await asyncio.sleep(2.5)
    assert activity_tracker_with_inactive.get_activity(area_id) == "empty"
    assert mock_coordinator.async_send_area_update.call_count >= 2


@pytest.mark.asyncio
async def test_reactivation_during_inactive_returns_to_movement(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    await asyncio.sleep(2.5)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"


@pytest.mark.asyncio
async def test_inactive_is_not_directly_detected(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
):
    area_id = "living_room"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)

    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    assert activity == "empty"
    assert activity != "inactive"


@pytest.mark.asyncio
async def test_complete_transition_chain(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"

    await asyncio.sleep(2.5)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "empty"


@pytest.mark.asyncio
async def test_timeout_cancelled_on_inactive_reactivation(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"
    assert area_id in activity_tracker_with_inactive._timeout_tasks

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.1)
    timeout_task = activity_tracker_with_inactive._timeout_tasks.get(area_id)
    assert timeout_task is None or timeout_task.cancelled() or timeout_task.done()


@pytest.mark.asyncio
async def test_multiple_areas_independent_inactive_transitions(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    area1 = "living_room"
    area2 = "kitchen"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    await activity_tracker_with_inactive.async_evaluate_activity(area1)
    assert activity_tracker_with_inactive.get_activity(area1) == "movement"

    await asyncio.sleep(0.5)

    await activity_tracker_with_inactive.async_evaluate_activity(area2)
    assert activity_tracker_with_inactive.get_activity(area2) == "movement"

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area1)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area1) == "inactive"

    await asyncio.sleep(1)

    await activity_tracker_with_inactive.async_evaluate_activity(area2)
    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area2) == "inactive"

    await asyncio.sleep(1.5)
    assert activity_tracker_with_inactive.get_activity(area1) == "empty"
    assert activity_tracker_with_inactive.get_activity(area2) == "inactive"

    await asyncio.sleep(1)
    assert activity_tracker_with_inactive.get_activity(area2) == "empty"


@pytest.mark.asyncio
async def test_get_next_activity_returns_correct_transition(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
):
    assert activity_tracker_with_inactive._get_next_activity("movement") == "inactive"
    assert activity_tracker_with_inactive._get_next_activity("inactive") == "empty"
    assert activity_tracker_with_inactive._get_next_activity("empty") is None
    assert activity_tracker_with_inactive._get_next_activity("nonexistent") is None


@pytest.mark.asyncio
async def test_inactive_transitions_to_empty_despite_continuous_reevaluation(
    hass: HomeAssistant,
    activity_tracker_with_inactive: ActivityTracker,
    mock_condition_evaluator: MagicMock,
    mock_coordinator: MagicMock,
):
    """
    Test that simulates real production behavior where the coordinator
    continuously re-evaluates activities (e.g., heartbeat every 60s, state changes).

    This test catches the bug where re-evaluation during transition state
    would cancel the timeout, causing the activity to stay stuck on "inactive".
    """
    area_id = "living_room"
    activity_tracker_with_inactive.coordinator = mock_coordinator

    # Start with movement
    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    activity = await activity_tracker_with_inactive.async_evaluate_activity(area_id)
    assert activity == "movement"

    # Movement conditions stop, should transition to inactive
    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await activity_tracker_with_inactive.async_evaluate_activity(area_id)

    await asyncio.sleep(0.2)
    assert activity_tracker_with_inactive.get_activity(area_id) == "inactive"

    # Simulate continuous re-evaluation (like coordinator heartbeat or state changes)
    # This should NOT cancel the timeout - the activity should still transition to empty
    for i in range(3):
        await asyncio.sleep(0.5)
        # Re-evaluate activity (conditions still false)
        await activity_tracker_with_inactive.async_evaluate_activity(area_id)
        current = activity_tracker_with_inactive.get_activity(area_id)
        # Should still be inactive until timeout expires
        if i < 2:
            assert (
                current == "inactive"
            ), f"Iteration {i}: Expected inactive, got {current}"

    # After the 2-second timeout (plus our 1.5s of re-evaluations), should transition to empty
    await asyncio.sleep(1)
    final_activity = activity_tracker_with_inactive.get_activity(area_id)
    assert (
        final_activity == "empty"
    ), f"Expected empty after timeout, got {final_activity}"


# --- Issue #42: the inactive dim runs once per entry, on the real path ---------
#
# Real ActivityTracker, RuleEngine, ActionExecutor and coordinator update, with
# real entity states. Only the light services are recorded instead of acting, and
# they suspend like a real light does: a cancelled caller never reaches the record.

AREA = "kitchen"
DIMMABLE = "light.spot"
ONOFF = "light.evier"
GROUP = "light.linus_dashboard_all_lights_area_kitchen"
SWITCH = f"switch.linus_brain_feature_automatic_lighting_{AREA}"


@pytest_asyncio.fixture
async def lighting(hass, activity_tracker_with_inactive, mock_condition_evaluator):
    """Wire the real chain: sensor state -> coordinator update -> rule -> service."""
    calls: list[dict] = []

    async def record(call: ServiceCall) -> None:
        await asyncio.sleep(0)
        calls.append({"service": call.service, **call.data})

    hass.services.async_register("light", "turn_on", record)
    hass.services.async_register("light", "turn_off", record)
    hass.states.async_set(SWITCH, "on")
    hass.states.async_set(
        DIMMABLE, "on", {"supported_color_modes": ["brightness"], "brightness": 200}
    )
    hass.states.async_set(ONOFF, "on", {"supported_color_modes": ["onoff"]})
    hass.states.async_set(
        GROUP,
        "on",
        {"supported_color_modes": ["brightness"], "entity_id": [DIMMABLE, ONOFF]},
    )

    app_storage = MagicMock(spec=AppStorage)
    app_storage.get_app.return_value = deepcopy(DEFAULT_AUTOLIGHT_APP)
    engine = RuleEngine(
        hass,
        "entry",
        activity_tracker=activity_tracker_with_inactive,
        app_storage=app_storage,
    )
    engine._assignments[AREA] = {"app_id": "automatic_lighting"}
    engine.condition_evaluator.evaluate_conditions = AsyncMock(return_value=True)
    engine.entity_resolver.resolve_entity = MagicMock(
        return_value=[DIMMABLE, ONOFF, GROUP]
    )

    coordinator = MagicMock(spec=LinusBrainCoordinator)
    coordinator.previous_activities = {}
    coordinator.last_rules = {}
    coordinator.active_presence_entities = {}
    coordinator.activity_tracker = activity_tracker_with_inactive
    coordinator.rule_engine = engine

    async def send_area_update(area: str) -> None:
        await LinusBrainCoordinator.async_send_area_update(coordinator, area)

    coordinator.async_send_area_update = send_area_update
    activity_tracker_with_inactive.coordinator = coordinator
    coordinator.area_manager = MagicMock()
    coordinator.area_manager.get_area_state = AsyncMock(return_value={"area_id": AREA})
    hass.data.setdefault(DOMAIN, {})["entry"] = {"coordinator": coordinator}

    async def update() -> None:
        """What an illuminance change does: EventListener -> coordinator update."""
        await send_area_update(AREA)
        await hass.async_block_till_done()

    async def enter(activity: str) -> None:
        """Enter an activity the way the tracker does, then update."""
        mock_condition_evaluator.evaluate_conditions = AsyncMock(
            return_value=activity == "movement"
        )
        state = activity_tracker_with_inactive._area_states.setdefault(AREA, {})
        state["activity"] = activity
        state["activity_start"] = datetime.now().astimezone()
        await update()

    def expire_cooldowns() -> None:
        for key in engine._last_triggered:
            engine._last_triggered[key] -= timedelta(seconds=COOLDOWN_SECONDS + 1)

    mock_condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    yield SimpleNamespace(
        engine=engine,
        calls=calls,
        tracker=activity_tracker_with_inactive,
        coordinator=coordinator,
        update=update,
        enter=enter,
        expire_cooldowns=expire_cooldowns,
    )
    for task in activity_tracker_with_inactive._timeout_tasks.values():
        task.cancel()


def _dims(calls: list[dict]) -> list[dict]:
    return [c for c in calls if "brightness_step_pct" in c]


async def test_timeout_into_inactive_really_dims_once(hass, lighting):
    """movement -> inactive by timeout: the handler must survive its own rescheduling."""
    tracker = lighting.tracker
    tracker._activities["movement"]["timeout_seconds"] = 0.01
    await lighting.enter("movement")
    lighting.calls.clear()

    # The sensors stop: this schedules the movement timeout, the real way in
    tracker.condition_evaluator.evaluate_conditions = AsyncMock(return_value=False)
    await tracker.async_evaluate_activity(AREA)
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()

    assert tracker.get_activity(AREA) == "inactive"
    assert len(_dims(lighting.calls)) == 1
    assert lighting.coordinator.last_rules[AREA]["activity"] == "inactive"

    # Coming back right away still relights, inside the movement cooldown
    lighting.calls.clear()
    await lighting.enter("movement")
    assert [c for c in lighting.calls if c.get("brightness_pct") == 100]


async def test_repeated_evaluations_dim_only_once(lighting):
    """The kitchen log: lux changes every 5 s used to replay the dim until empty."""
    await lighting.enter("inactive")
    for _ in range(5):
        await lighting.update()

    assert len(_dims(lighting.calls)) == 1


async def test_no_second_dim_after_the_cooldown_expires(lighting):
    """inactive_timeout (60 s) outlasts the cooldown (30 s): it must not replay."""
    await lighting.enter("inactive")
    lighting.expire_cooldowns()
    await lighting.update()

    assert len(_dims(lighting.calls)) == 1


async def test_concurrent_evaluations_dim_only_once(hass, lighting):
    """An evaluation starting during the service call must not dim a second time."""
    release = asyncio.Event()
    calls = lighting.calls

    async def slow(call: ServiceCall) -> None:
        calls.append({"service": call.service, **call.data})
        await release.wait()

    hass.services.async_register("light", "turn_on", slow)
    state = lighting.engine.activity_tracker._area_states.setdefault(AREA, {})
    state["activity"] = "inactive"
    state["activity_start"] = datetime.now().astimezone()

    first = asyncio.create_task(lighting.engine._async_evaluate_and_execute(AREA))
    await asyncio.sleep(0)
    second = asyncio.create_task(lighting.engine._async_evaluate_and_execute(AREA))
    await asyncio.sleep(0.01)
    release.set()
    await asyncio.gather(first, second)

    assert len(_dims(calls)) == 1


async def test_environmental_trigger_does_not_replay_the_dim(lighting):
    """A became_dark transition reaches the same action: still once per entry."""
    await lighting.enter("inactive")
    await lighting.engine._async_evaluate_and_execute(AREA, is_environmental=True)

    assert len(_dims(lighting.calls)) == 1


async def test_failed_dim_is_retried_once(hass, lighting):
    """A service error must not use up the entry: the next evaluation dims, then stops."""
    calls = lighting.calls
    fail = [True]

    async def flaky(call: ServiceCall) -> None:
        await asyncio.sleep(0)
        if fail:
            fail.pop()
            raise HomeAssistantError("light unreachable")
        calls.append({"service": call.service, **call.data})

    hass.services.async_register("light", "turn_on", flaky)
    await lighting.enter("inactive")
    assert _dims(calls) == []

    await lighting.update()
    await lighting.update()

    assert len(_dims(calls)) == 1


async def test_each_new_entry_dims_again(lighting):
    """Once per entry, not once for good: leaving and coming back dims again."""
    await lighting.enter("inactive")
    await lighting.enter("movement")
    lighting.expire_cooldowns()
    await lighting.enter("inactive")

    assert len(_dims(lighting.calls)) == 2


async def test_quick_reentry_does_not_bypass_the_inactive_cooldown(lighting, caplog):
    """inactive -> movement with its rule unmet -> inactive: last_rules still says inactive."""
    await lighting.enter("inactive")

    # Movement whose own rule does not run (bright room): last_rules stays on inactive
    lighting.engine.condition_evaluator.evaluate_conditions = AsyncMock(
        return_value=False
    )
    await lighting.enter("movement")
    lighting.engine.condition_evaluator.evaluate_conditions = AsyncMock(
        return_value=True
    )
    await lighting.enter("inactive")

    assert len(_dims(lighting.calls)) == 1
    assert "Bypassing cooldown" not in caplog.text


async def test_dim_reaches_dimmable_light_directly_and_nothing_else(lighting):
    """No on/off light, no group doubling its members: one target, one step."""
    await lighting.enter("inactive")

    assert _dims(lighting.calls)[0]["entity_id"] == [DIMMABLE]


async def test_inactive_back_to_movement_still_bypasses_cooldown(lighting):
    """Coming back relights at once, even inside the movement cooldown."""
    await lighting.enter("movement")
    await lighting.enter("inactive")
    lighting.calls.clear()

    await lighting.enter("movement")

    relit = [c for c in lighting.calls if c.get("brightness_pct") == 100]
    assert len(relit) == 1


async def test_inactive_to_empty_turns_everything_off(lighting):
    """The on/off light, spared by the dim, goes off with the rest at empty."""
    await lighting.enter("inactive")
    lighting.calls.clear()

    await lighting.enter("empty")

    assert lighting.calls[0]["service"] == "turn_off"
    assert set(lighting.calls[0]["entity_id"]) == {DIMMABLE, ONOFF}


# --- TK-411: the dim never turns a weak light off, whatever triggers it ---------

ILLUMINANCE = "sensor.kitchen_illuminance"


@pytest.mark.parametrize("brightness", [20, None])
async def test_light_at_floor_stays_on_until_empty(hass, lighting, brightness):
    """At or below the step, or unknown: no command until empty turns it off."""
    attributes = {"supported_color_modes": ["brightness"]}
    if brightness is not None:
        attributes["brightness"] = brightness
    hass.states.async_set(DIMMABLE, "on", attributes)

    await lighting.enter("inactive")
    assert _dims(lighting.calls) == []

    await lighting.enter("empty")
    assert lighting.calls[-1]["service"] == "turn_off"
    assert DIMMABLE in lighting.calls[-1]["entity_id"]


async def test_falling_illuminance_readings_dim_only_once(hass, lighting):
    """The real EventListener on the HA bus: the dim lowers the lux, lux re-evaluates."""
    lighting.tracker._activities["inactive"]["timeout_seconds"] = 60
    lighting.coordinator.area_manager.get_entity_area = MagicMock(return_value=AREA)
    listener = EventListener(hass, lighting.coordinator)
    # The debounce only groups readings together: without it is the worst case
    listener._debounce_interval = 0
    hass.states.async_set(ILLUMINANCE, "22", {"device_class": "illuminance"})
    await listener.async_start_listening()
    try:
        await lighting.enter("inactive")
        triggers = lighting.engine._stats["total_triggers"]

        for i, lux in enumerate(["18", "14", "10", "6", "2"]):
            if i == 2:
                lighting.expire_cooldowns()
            hass.states.async_set(ILLUMINANCE, lux, {"device_class": "illuminance"})
            await hass.async_block_till_done()

        # Every reading reached the rule engine, and none replayed the dim
        assert lighting.engine._stats["total_triggers"] == triggers + 5
        assert len(_dims(lighting.calls)) == 1
    finally:
        await listener.async_stop_listening()
