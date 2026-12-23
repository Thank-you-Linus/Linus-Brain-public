"""
Unit tests for environmental state change triggers.

Tests that rule engine responds to environmental changes (illuminance, sun elevation)
even when activity remains constant, for rules with area_state conditions.
"""

import asyncio
import importlib
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import State

from ..const import BRIGHT_OFF_SETTLE_SECONDS, ENVIRONMENTAL_EXIT_DELAY_SECONDS
from ..utils import rule_engine as rule_engine_module
from ..utils.rule_engine import RuleEngine
from .conftest import RULE_ENGINE_MODULES


async def _settle(engine: RuleEngine, *, exits: bool = True) -> None:
    """Run the scheduled evaluations, then the exits they scheduled.

    Meant for a debounce patched to 0 (see ``fast_debounce``); with ``exits``
    the brightness exits are awaited too, so the exit delay must be short.
    """
    task_maps = (
        (engine._debounce_tasks, engine._exit_timeout_tasks)
        if exits
        else (engine._debounce_tasks,)
    )
    for tasks in task_maps:
        pending = [task for task in tasks.values() if not task.done()]
        if pending:
            await asyncio.gather(*pending)


def _lux_event(old: float, new: float) -> MagicMock:
    """A new value of the salon's illuminance sensor, as hass fires it."""
    event = MagicMock()
    event.data = {
        "entity_id": "sensor.salon_illuminance",
        "old_state": State("sensor.salon_illuminance", str(old)),
        "new_state": State("sensor.salon_illuminance", str(new)),
    }
    return event


@pytest.fixture
def fast_debounce(monkeypatch):
    """Evaluate a state change at once instead of after DEBOUNCE_SECONDS."""
    monkeypatch.setattr(rule_engine_module, "DEBOUNCE_SECONDS", 0)


@pytest.fixture
def mock_hass():
    """Mock Home Assistant instance."""
    hass = MagicMock()
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=None)
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.data = {}
    return hass


@pytest.fixture
def mock_activity_tracker():
    """Mock ActivityTracker."""
    tracker = MagicMock()
    tracker.async_initialize = AsyncMock()
    tracker.async_evaluate_activity = AsyncMock(return_value="movement")
    tracker.get_activity = MagicMock(return_value="movement")
    return tracker


@pytest.fixture
def mock_app_storage():
    """Mock AppStorage with autolight app."""
    storage = MagicMock()

    # Autolight app with area_state condition
    autolight_app = {
        "app_id": "autolight",
        "app_name": "Automatic Lighting",
        "activity_actions": {
            "occupied": {
                "conditions": [
                    {
                        "condition": "area_state",
                        "area_id": "current",
                        "attribute": "is_dark",
                    }
                ],
                "actions": [
                    {
                        "service": "light.turn_on",
                        "domain": "light",
                        "area": "current",
                        "data": {"brightness_pct": 100},
                    }
                ],
                "logic": "and",
            },
            "movement": {
                "conditions": [
                    {
                        "condition": "area_state",
                        "area_id": "current",
                        "attribute": "is_dark",
                    }
                ],
                "actions": [
                    {
                        "service": "light.turn_on",
                        "domain": "light",
                        "area": "current",
                        "data": {"brightness_pct": 100},
                    }
                ],
                "logic": "and",
            },
            "empty": {
                "conditions": [],
                "actions": [
                    {
                        "service": "light.turn_off",
                        "domain": "light",
                        "area": "current",
                    }
                ],
                "logic": "and",
            },
        },
    }

    storage.get_assignments = MagicMock(
        return_value={
            "salon": {
                "area_id": "salon",
                "app_id": "autolight",
                "enabled": True,
            }
        }
    )
    storage.get_assignment = MagicMock(
        return_value={
            "area_id": "salon",
            "app_id": "autolight",
            "enabled": True,
        }
    )
    storage.get_app = MagicMock(return_value=autolight_app)
    storage.get_apps = MagicMock(return_value={"autolight": autolight_app})
    storage.remove_assignment = MagicMock()
    storage.async_save = AsyncMock(return_value=True)
    return storage


@pytest.fixture
def mock_area_manager():
    """Mock AreaManager with environmental entities."""
    manager = MagicMock()

    # Return environmental entities when requested
    def get_area_entities(area_id, domain=None, device_class=None):
        if domain == "sensor" and device_class == "illuminance":
            return ["sensor.salon_illuminance"]
        if domain == "binary_sensor" and device_class == "motion":
            return ["binary_sensor.salon_motion"]
        return []

    manager.get_area_entities = MagicMock(side_effect=get_area_entities)
    return manager


@pytest.fixture
def rule_engine(mock_hass, mock_activity_tracker, mock_app_storage, mock_area_manager):
    """Create RuleEngine instance."""
    return RuleEngine(
        mock_hass,
        "test_entry",
        mock_activity_tracker,
        mock_app_storage,
        mock_area_manager,
    )


class TestEnvironmentalEntityTracking:
    """Test that environmental entities are tracked when area_state conditions exist."""

    @pytest.mark.asyncio
    async def test_enable_area_tracks_environmental_entities(
        self, rule_engine, mock_area_manager, mock_hass
    ):
        """Test that environmental entities are tracked when app uses area_state."""
        # Mock sun.sun entity exists
        mock_hass.states.get = MagicMock(return_value=MagicMock())

        await rule_engine.async_initialize()

        # Check that environmental entities were identified
        environmental_entities = rule_engine._get_area_environmental_entities("salon")

        assert "sensor.salon_illuminance" in environmental_entities
        assert "sun.sun" in environmental_entities

    @pytest.mark.asyncio
    async def test_enable_area_without_area_state_skips_environmental(
        self, rule_engine, mock_app_storage, mock_area_manager
    ):
        """Test that environmental entities are NOT tracked when no area_state conditions."""
        # Create app without area_state condition
        app_without_area_state = {
            "app_id": "simple_light",
            "activity_actions": {
                "movement": {
                    "conditions": [],
                    "actions": [
                        {
                            "service": "light.turn_on",
                            "domain": "light",
                            "area": "current",
                        }
                    ],
                }
            },
        }

        mock_app_storage.get_app = MagicMock(return_value=app_without_area_state)

        await rule_engine.async_initialize()

        # Environmental entities should not be tracked
        # Only presence entities should be tracked
        assert len(rule_engine._listeners.get("salon", [])) > 0


class TestEnvironmentalChangeTriggersEvaluation:
    """Test that environmental changes trigger rule evaluation."""

    @pytest.mark.asyncio
    async def test_illuminance_change_triggers_evaluation(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that illuminance sensor change triggers rule evaluation."""
        # Setup: Area with movement, lights should respond to lux changes
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Mock environmental state showing transition from bright to dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Verify area is enabled (has listeners)
        assert "salon" in rule_engine._listeners

        # Now simulate transition to dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Simulate illuminance sensor change
        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        # This should trigger evaluation
        rule_engine._async_state_change_handler(event)

        # Wait for debounce
        await asyncio.sleep(2.5)

        # Verify evaluation was triggered using get_activity (environmental trigger)
        # NOT async_evaluate_activity (which would recalculate from sensors)
        mock_activity_tracker.get_activity.assert_called()

    @pytest.mark.asyncio
    async def test_sun_change_triggers_evaluation(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that sun.sun entity change triggers rule evaluation."""
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Mock environmental state showing bright initially
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Now simulate transition to dark (sun setting)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Simulate sun.sun change (e.g., elevation crosses threshold)
        event = MagicMock()
        event.data = {"entity_id": "sun.sun"}

        rule_engine._async_state_change_handler(event)

        await asyncio.sleep(2.5)

        # Verify evaluation was triggered using get_activity (environmental trigger)
        # NOT async_evaluate_activity (which would recalculate from sensors)
        mock_activity_tracker.get_activity.assert_called()

    @pytest.mark.asyncio
    async def test_environmental_change_respects_debounce(
        self, rule_engine, mock_hass, mock_activity_tracker
    ):
        """Test that rapid environmental changes are debounced."""
        mock_hass.states.get = MagicMock(return_value=MagicMock())
        await rule_engine.async_initialize()

        # Simulate multiple rapid illuminance changes
        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(0.1)
        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(0.1)
        rule_engine._async_state_change_handler(event)

        # Wait for debounce
        await asyncio.sleep(2.5)

        # Should only trigger once due to debounce
        # Each change cancels the previous pending task
        assert mock_activity_tracker.async_evaluate_activity.call_count <= 2


class TestHelperMethods:
    """Test helper methods for environmental entity detection."""

    def test_has_area_state_condition_simple(self, rule_engine):
        """Test detection of area_state condition in simple list."""
        conditions = [{"condition": "area_state", "attribute": "is_dark"}]

        assert rule_engine._has_area_state_condition(conditions) is True

    def test_has_area_state_condition_nested_and(self, rule_engine):
        """Test detection of area_state condition in nested AND."""
        conditions = [
            {
                "condition": "and",
                "conditions": [
                    {"condition": "state", "entity_id": "light.test", "state": "off"},
                    {"condition": "area_state", "attribute": "is_dark"},
                ],
            }
        ]

        assert rule_engine._has_area_state_condition(conditions) is True

    def test_has_area_state_condition_nested_or(self, rule_engine):
        """Test detection of area_state condition in nested OR."""
        conditions = [
            {
                "condition": "or",
                "conditions": [
                    {"condition": "area_state", "attribute": "is_dark"},
                    {"condition": "time", "after": "22:00"},
                ],
            }
        ]

        assert rule_engine._has_area_state_condition(conditions) is True

    def test_has_area_state_condition_none(self, rule_engine):
        """Test no detection when no area_state condition exists."""
        conditions = [
            {"condition": "state", "entity_id": "light.test", "state": "off"},
            {"condition": "time", "after": "22:00"},
        ]

        assert rule_engine._has_area_state_condition(conditions) is False

    def test_has_area_state_condition_empty(self, rule_engine):
        """Test empty conditions list."""
        assert rule_engine._has_area_state_condition([]) is False


class TestEnvironmentalStateTracking:
    """Test environmental state tracking and transition detection."""

    def test_get_current_environmental_state(self, rule_engine, mock_area_manager):
        """Test getting current environmental state from area manager."""
        # Mock area_manager.get_area_environmental_state
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        state = rule_engine._get_current_environmental_state("salon")

        assert state == {"is_dark": True}
        mock_area_manager.get_area_environmental_state.assert_called_with("salon")

    def test_detect_environmental_transition_became_dark(self, rule_engine):
        """Test detection of became_dark transition."""
        area_id = "salon"

        # Set previous state: not dark
        rule_engine._previous_env_state[area_id] = {
            "is_dark": False,
        }

        # Current state: now dark
        current_state = {"is_dark": True}

        transition = rule_engine._detect_environmental_transition(
            area_id, current_state
        )

        assert transition == "became_dark"

    def test_detect_environmental_transition_no_change(self, rule_engine):
        """Test no transition when state unchanged."""
        area_id = "salon"

        # Set previous state: dark
        rule_engine._previous_env_state[area_id] = {
            "is_dark": True,
        }

        # Current state: still dark
        current_state = {"is_dark": True}

        transition = rule_engine._detect_environmental_transition(
            area_id, current_state
        )

        assert transition is None

    def test_detect_environmental_transition_no_previous_state(self, rule_engine):
        """Test no transition on first check (no previous state)."""
        area_id = "salon"

        # No previous state
        current_state = {"is_dark": True}

        transition = rule_engine._detect_environmental_transition(
            area_id, current_state
        )

        assert transition is None

    @pytest.mark.asyncio
    async def test_environmental_state_cache_initialized_on_enable(
        self, rule_engine, mock_hass, mock_area_manager
    ):
        """Test that environmental state cache is initialized when area enabled."""
        mock_hass.states.get = MagicMock(return_value=MagicMock())
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Check cache was initialized for salon
        assert "salon" in rule_engine._previous_env_state
        assert rule_engine._previous_env_state["salon"] == {
            "is_dark": False,
        }

    @pytest.mark.asyncio
    async def test_environmental_state_cache_cleared_on_disable(
        self, rule_engine, mock_hass, mock_area_manager
    ):
        """Test that environmental state cache is cleared when area disabled."""
        mock_hass.states.get = MagicMock(return_value=MagicMock())
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Verify cache exists
        assert "salon" in rule_engine._previous_env_state

        # Disable area
        await rule_engine.disable_area("salon")

        # Cache should be cleared
        assert "salon" not in rule_engine._previous_env_state


class TestEnvironmentalCooldown:
    """Test separate cooldown for environmental triggers."""

    @pytest.mark.asyncio
    async def test_environmental_triggers_use_separate_cooldown(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that environmental triggers use separate cooldown key."""
        # Mock condition evaluator to return True so execution completes
        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            return_value=True
        )

        # Mock action executor to succeed
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state to be "on" so app is enabled
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # Trigger an environmental evaluation
        await rule_engine._async_evaluate_and_execute("salon", is_environmental=True)

        # Check that environmental cooldown key was created (enter actions)
        assert "salon" in rule_engine._last_environmental_action
        assert "enter" in rule_engine._last_environmental_action["salon"]

    @pytest.mark.asyncio
    async def test_environmental_cooldown_is_configurable(self, rule_engine):
        """Test that environmental cooldown is configurable via app_storage."""
        from ..utils.rule_engine import (
            COOLDOWN_SECONDS,
            DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL,
        )

        # Default environmental check interval should be reasonable
        assert DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL == 30
        assert COOLDOWN_SECONDS == 30

        # Test that environmental cooldown can be configured
        rule_engine.app_storage._data["environmental_check_interval"] = 60
        assert rule_engine._check_environmental_cooldown("test_area", "enter") is True

    def test_check_cooldown_environmental_trigger(self, rule_engine):
        """Test cooldown check for environmental triggers."""
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        area_id = "salon"

        # Set environmental trigger timestamp 10 seconds ago (enter action)
        rule_engine._last_environmental_action[area_id] = {
            "enter": dt_util.utcnow() - timedelta(seconds=10)
        }

        # Should still be in cooldown (default 30 second cooldown)
        assert rule_engine._check_environmental_cooldown(area_id, "enter") is False

        # Set environmental trigger timestamp 35 seconds ago
        rule_engine._last_environmental_action[area_id] = {
            "enter": dt_util.utcnow() - timedelta(seconds=35)
        }

        # Should be out of cooldown now
        assert rule_engine._check_environmental_cooldown(area_id, "enter") is True

    def test_check_cooldown_activity_trigger_independent(self, rule_engine):
        """Test that activity and environmental cooldowns are independent."""
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        area_id = "salon"
        activity = "movement"

        # Set environmental trigger timestamp 10 seconds ago (still in cooldown, enter action)
        rule_engine._last_environmental_action[area_id] = {
            "enter": dt_util.utcnow() - timedelta(seconds=10)
        }

        # Environmental trigger should be in cooldown
        assert rule_engine._check_environmental_cooldown(area_id, "enter") is False

        # Activity trigger should not be affected by environmental cooldown
        assert rule_engine._check_cooldown(area_id, activity) is True

        # Set activity trigger timestamp 10 seconds ago
        rule_engine._last_triggered[f"{area_id}_{activity}"] = (
            dt_util.utcnow() - timedelta(seconds=10)
        )

        # Activity should be in cooldown (30 second cooldown)
        assert rule_engine._check_cooldown(area_id, activity) is False

        # Environmental cooldown should still be in cooldown independently
        assert rule_engine._check_environmental_cooldown(area_id, "enter") is False


class TestEnvironmentalTriggersIntegration:
    """Integration tests for end-to-end environmental trigger flow."""

    @pytest.mark.asyncio
    async def test_illuminance_transition_to_dark_turns_on_lights(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test full flow: area becomes dark → lights turn ON (with presence)."""
        # Setup: Area has presence (movement), initially bright
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator to return True (is_dark condition met)
        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            return_value=True
        )

        # Mock action executor to succeed
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state to be "on" so app is enabled
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial state: bright (is_dark=False)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        # Initialize rule engine
        await rule_engine.async_initialize()

        # Verify initial cache
        assert rule_engine._previous_env_state["salon"]["is_dark"] is False

        # Transition: area becomes dark (is_dark=True)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Simulate illuminance sensor change
        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        # Trigger state change handler
        rule_engine._async_state_change_handler(event)

        # Wait for debounce
        await asyncio.sleep(2.5)

        # Verify get_activity was used (environmental trigger preserves activity)
        # NOT async_evaluate_activity (which would recalculate from sensors)
        mock_activity_tracker.get_activity.assert_called_with("salon")

        # Verify conditions were evaluated
        rule_engine.condition_evaluator.evaluate_conditions.assert_called()

        # Verify actions were executed (lights turned on)
        rule_engine.action_executor.execute_actions.assert_called()

        # Verify environmental cooldown was set (enter action)
        assert "salon" in rule_engine._last_environmental_action
        assert "enter" in rule_engine._last_environmental_action["salon"]

        # Verify cache was updated
        assert rule_engine._previous_env_state["salon"]["is_dark"] is True

    @pytest.mark.asyncio
    async def test_no_transition_skips_evaluation(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that environmental entity change WITHOUT transition skips evaluation."""
        # Setup: Area dark, and stays dark
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )

        # Mock hass states
        mock_hass.states.get = MagicMock(return_value=MagicMock())

        # Initial state: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Initialize rule engine
        await rule_engine.async_initialize()

        # Reset mock to track new calls
        mock_activity_tracker.async_evaluate_activity.reset_mock()

        # Same state: still dark (illuminance goes from 10 → 15 lux, both < 20)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Simulate illuminance sensor change (but no transition)
        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        # Trigger state change handler
        rule_engine._async_state_change_handler(event)

        # Wait for debounce
        await asyncio.sleep(2.5)

        # Verify evaluation was NOT triggered (no transition)
        mock_activity_tracker.async_evaluate_activity.assert_not_called()

    @pytest.mark.asyncio
    async def test_environmental_cooldown_prevents_rapid_retriggering(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that environmental cooldown prevents rapid re-triggering."""
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        # Setup
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            return_value=True
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state to be "on" so app is enabled
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: bright
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # First transition: bright → dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify first execution
        assert rule_engine.action_executor.execute_actions.call_count == 1

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Second transition: dark → bright (immediately, within cooldown)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify second execution was BLOCKED by cooldown
        rule_engine.action_executor.execute_actions.assert_not_called()

        # Simulate 35 seconds passing (update environmental cooldown)
        rule_engine._last_environmental_action["salon"] = {
            "enter": dt_util.utcnow() - timedelta(seconds=35),
            "exit": dt_util.utcnow() - timedelta(seconds=35),
        }

        # Third transition: bright → dark (after cooldown expired)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify third execution succeeded (cooldown expired)
        assert rule_engine.action_executor.execute_actions.call_count == 1

    @pytest.mark.asyncio
    async def test_sun_elevation_transition_triggers_evaluation(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """Test that sun elevation crossing threshold triggers evaluation."""
        # Setup: Area with presence, no illuminance sensor (relies on sun)
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            return_value=True
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state to be "on" so app is enabled
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: sun above horizon (bright)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Transition: sun sets below horizon (dark)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        # Simulate sun.sun state change (elevation crosses threshold)
        event = MagicMock()
        event.data = {"entity_id": "sun.sun"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify get_activity was used (environmental trigger preserves activity)
        # NOT async_evaluate_activity (which would recalculate from sensors)
        mock_activity_tracker.get_activity.assert_called_with("salon")
        rule_engine.action_executor.execute_actions.assert_called()

        # Verify environmental cooldown was set (enter action)
        assert "salon" in rule_engine._last_environmental_action
        assert "enter" in rule_engine._last_environmental_action["salon"]


@pytest.fixture
def autolight_app_with_exit():
    """Create autolight app config with on_exit actions."""
    return {
        "app_id": "autolight",
        "app_name": "Automatic Lighting",
        "activity_actions": {
            "movement": {
                "conditions": [
                    {
                        "condition": "area_state",
                        "area_id": "current",
                        "attribute": "is_dark",
                    }
                ],
                "actions": [
                    {
                        "service": "light.turn_on",
                        "domain": "light",
                        "area": "current",
                        "data": {"brightness_pct": 100},
                    }
                ],
                "on_exit": [
                    {
                        "service": "light.turn_off",
                        "domain": "light",
                        "area": "current",
                    }
                ],
                "logic": "and",
            },
            "empty": {
                "conditions": [],
                "actions": [
                    {
                        "service": "light.turn_off",
                        "domain": "light",
                        "area": "current",
                    }
                ],
                "logic": "and",
            },
        },
    }


class TestEnterExitCooldownSeparation:
    """Test that enter and exit cooldowns are separate and independent."""

    @pytest.mark.asyncio
    async def test_enter_and_exit_cooldowns_are_independent(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
    ):
        """Test that turning lights ON doesn't prevent turning them OFF immediately."""

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator: True when dark, False when bright
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state to be "on" so app is enabled
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: bright
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # First transition: bright → dark (should turn lights ON)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify lights turned on
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "salon" in rule_engine._last_environmental_action
        assert "enter" in rule_engine._last_environmental_action["salon"]

        # Store the enter cooldown timestamp
        enter_cooldown_time = rule_engine._last_environmental_action["salon"]["enter"]

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Second transition: dark → bright (should turn lights OFF immediately)
        # This tests that exit actions are NOT blocked by enter cooldown
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify lights turned off (exit action succeeded despite enter cooldown)
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "exit" in rule_engine._last_environmental_action["salon"]

        # Verify enter cooldown is still set and hasn't changed
        assert (
            rule_engine._last_environmental_action["salon"]["enter"]
            == enter_cooldown_time
        )

    @pytest.mark.asyncio
    async def test_dark_again_after_brightness_turn_off_suspends_bright_off(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
    ):
        """OFF for brightness, then dark again at once: ON, and the suspension is set.

        Rewritten for issue #4: this test used to assert that a third transition
        (OFF again) was blocked by the exit cooldown. Exits no longer consult that
        cooldown, because a blocked exit was lost. A dark first reading after a
        turn-off for brightness means the lamps reached the sensor: the rule engine
        turns them back on and suspends turning off for brightness, which
        AreaManager enforces by keeping the area dark until it is empty
        (test_area_manager.py, TestBrightnessFlapping).
        """
        # The sensor has a value: each event below is a reading of the area
        mock_area_manager.get_area_illuminance = MagicMock(return_value=5.0)

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # First: dark → bright (turn OFF)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        rule_engine._async_state_change_handler(_lux_event(5, 200))
        await asyncio.sleep(2.5)

        # Verify lights turned off
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "salon" in rule_engine._last_environmental_action
        assert "exit" in rule_engine._last_environmental_action["salon"]

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Second: bright → dark (turn ON, should NOT be blocked by exit cooldown)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(_lux_event(200, 5))
        await asyncio.sleep(2.5)

        # Verify lights turned on (enter action not blocked by exit cooldown)
        assert rule_engine.action_executor.execute_actions.call_count == 1
        last_actions = rule_engine.action_executor.execute_actions.call_args[0][0]
        assert last_actions[0]["service"] == "light.turn_on"
        assert "enter" in rule_engine._last_environmental_action["salon"]

        # Dark at the first reading after the turn-off: the lamps reached the
        # sensor, brightness stops turning them off until the area is empty
        mock_area_manager.suspend_bright_off.assert_called_once_with("salon")

    @pytest.mark.asyncio
    async def test_self_correction_turns_lights_back_on_despite_enter_cooldown(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
    ):
        """ON → OFF for brightness → dark again: back ON, even in the enter cooldown.

        Rewritten for issue #4: this test used to assert that the third step (ON
        again) was blocked by the enter cooldown. That third step is the
        self-correction: the area is then suspended, kept dark until it is empty, so
        a blocked turn-on would leave it dark with the lights off. The mock below
        keeps the suspension the way AreaManager does.
        """
        # The sensor has a value: each event below is a reading of the area
        mock_area_manager.get_area_illuminance = MagicMock(return_value=5.0)
        suspended: set[str] = set()
        mock_area_manager.suspend_bright_off = MagicMock(side_effect=suspended.add)
        mock_area_manager.is_bright_off_suspended = MagicMock(
            side_effect=lambda area_id: area_id in suspended
        )

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: bright
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # First: bright → dark (turn ON)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(_lux_event(200, 5))
        await asyncio.sleep(2.5)

        # Verify lights turned on
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "salon" in rule_engine._last_environmental_action
        assert "enter" in rule_engine._last_environmental_action["salon"]

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Second: dark → bright (turn OFF, should NOT be blocked by enter cooldown)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        rule_engine._async_state_change_handler(_lux_event(5, 200))
        await asyncio.sleep(2.5)

        # Verify lights turned off (exit action not blocked by enter cooldown)
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "exit" in rule_engine._last_environmental_action["salon"]

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Third: bright → dark within the enter cooldown of the first ON, at the
        # first reading after the OFF: the self-correction
        assert not rule_engine._check_environmental_cooldown("salon", "enter")
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(_lux_event(200, 5))
        await asyncio.sleep(2.5)

        # The lights are back on, and the area is suspended
        assert suspended == {"salon"}
        assert rule_engine.action_executor.execute_actions.call_count == 1
        last_actions = rule_engine.action_executor.execute_actions.call_args[0][0]
        assert last_actions[0]["service"] == "light.turn_on"

    @pytest.mark.asyncio
    async def test_cooldown_expires_allows_same_direction_action(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
    ):
        """Test that after cooldown expires, same direction action can execute again."""
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"
        )
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        # Mock switch state
        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: bright
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # First: bright → dark (turn ON)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify first ON
        assert rule_engine.action_executor.execute_actions.call_count == 1

        # Simulate cooldown expiration (6 minutes)
        rule_engine._last_environmental_action["salon"] = {
            "enter": dt_util.utcnow() - timedelta(minutes=6),
            "exit": dt_util.utcnow() - timedelta(minutes=6),
        }

        # Reset mock
        rule_engine.action_executor.execute_actions.reset_mock()

        # Second: simulate same transition again (bright → dark)
        # First go back to bright
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )
        rule_engine._previous_env_state["salon"]["is_dark"] = False

        # Then transition to dark again
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify second ON succeeded (cooldown expired)
        assert rule_engine.action_executor.execute_actions.call_count == 1

    @pytest.mark.asyncio
    async def test_environmental_transition_preserves_activity_state(
        self, rule_engine, mock_hass, mock_activity_tracker, mock_area_manager
    ):
        """
        Test that environmental transitions preserve current activity state.

        When lux changes (environmental trigger), the rule engine should use
        get_activity() to preserve the current state, not async_evaluate_activity()
        which would recalculate from sensors.

        Bug scenario: User is in "occupied" state, lux decreases, activity should
        stay "occupied" not downgrade to "movement".
        """
        # Setup: User is in "occupied" state
        mock_activity_tracker.get_activity = MagicMock(return_value="occupied")
        mock_activity_tracker.async_evaluate_activity = AsyncMock(
            return_value="movement"  # Would incorrectly downgrade if called
        )

        # Mock action executor
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: bright, occupied activity
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        await rule_engine.async_initialize()

        # Trigger environmental transition: bright → dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)

        # Verify that get_activity() was used (preserves state)
        mock_activity_tracker.get_activity.assert_called()

        # Verify that async_evaluate_activity() was NOT called
        # (would incorrectly recalculate from sensors)
        mock_activity_tracker.async_evaluate_activity.assert_not_called()

        # Verify the activity state passed to action executor is "occupied"
        # not "movement" (which async_evaluate_activity would have returned)
        if rule_engine.action_executor.execute_actions.call_count > 0:
            call_kwargs = rule_engine.action_executor.execute_actions.call_args[1]
            assert call_kwargs.get("current_activity") == "occupied"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("app_settings", "expected_delay"),
        [
            pytest.param({}, 300, id="app-without-delay-default"),
            pytest.param({"exit_delay_seconds": None}, 300, id="null-default"),
            pytest.param({"exit_delay_seconds": 120}, 120, id="cloud-delay-applied"),
            pytest.param({"exit_delay_seconds": 30}, 300, id="under-60s-default"),
        ],
    )
    async def test_exit_action_timeout_schedules_correctly(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
        monkeypatch,
        app_settings,
        expected_delay,
    ):
        """
        Exit actions wait the app's exit delay (5 minutes by default), not the
        activity timeout.

        Updated for issue #4: the delay used to be the activity's timeout, so a
        short one (1 s for movement) meant almost no delay. It is now
        ENVIRONMENTAL_EXIT_DELAY_SECONDS, whatever the activity's timeout (1 s here).
        Updated for issue #50: the app's exit_delay_seconds replaces it when
        usable (at least 60 s); missing, None or under 60 s, the default applies.
        """
        # The production delay, instead of the 0 s of the no_exit_delay fixture
        assert ENVIRONMENTAL_EXIT_DELAY_SECONDS == 300
        monkeypatch.setattr(
            rule_engine_module,
            "ENVIRONMENTAL_EXIT_DELAY_SECONDS",
            ENVIRONMENTAL_EXIT_DELAY_SECONDS,
        )

        # Use app with on_exit actions, and the app-level delay of the case
        mock_app_storage.get_app = MagicMock(
            return_value={**autolight_app_with_exit, **app_settings}
        )

        # Setup activity tracker with a short timeout, which the exit ignores
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")
        mock_activity_tracker._activities = {
            "movement": {
                "activity_id": "movement",
                "timeout_seconds": 1,
            }
        }

        # Mock condition evaluator: True when dark, False when bright
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # Transition: dark → bright (should schedule exit timeout)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)  # Wait for debounce

        # Verify exit actions were NOT executed immediately
        # (they should be scheduled in timeout)
        assert rule_engine.action_executor.execute_actions.call_count == 0

        # Verify timeout task was created, with the fixed delay
        assert "salon" in rule_engine._exit_timeout_tasks
        assert not rule_engine._exit_timeout_tasks["salon"].done()
        assert rule_engine._exit_timeout_metadata["salon"]["duration"] == expected_delay
        assert rule_engine.get_exit_timeout_remaining("salon") > expected_delay - 10

        rule_engine._cancel_exit_action_timeout("salon")

    @pytest.mark.asyncio
    async def test_exit_action_timeout_executes_after_timeout(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
        monkeypatch,
    ):
        """
        Test that exit actions execute after the exit delay expires.

        Updated for issue #4: the delay is ENVIRONMENTAL_EXIT_DELAY_SECONDS, shortened
        to 1 s here; the activity's timeout (10 min below) no longer counts.
        """
        monkeypatch.setattr(rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", 1)

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup activity tracker with a long timeout, which the exit ignores
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")
        mock_activity_tracker._activities = {
            "movement": {
                "activity_id": "movement",
                "timeout_seconds": 600,
            }
        }

        # Mock condition evaluator: True when dark, False when bright
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # Transition: dark → bright (should schedule exit timeout)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)  # Wait for debounce

        # Verify exit actions not executed yet
        assert rule_engine.action_executor.execute_actions.call_count == 0

        # Wait for timeout to expire
        await asyncio.sleep(1.5)

        # Verify exit actions were executed after timeout
        assert rule_engine.action_executor.execute_actions.call_count == 1

        # Verify timeout task is completed and cleaned up
        assert "salon" not in rule_engine._exit_timeout_tasks

    @pytest.mark.asyncio
    async def test_exit_action_timeout_cancelled_when_conditions_become_met(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
        monkeypatch,
    ):
        """
        Test that exit action timeout is cancelled when conditions become met again.

        Scenario: dark→bright (schedule exit timeout), then bright→dark before timeout
        expires. The pending exit timeout should be cancelled and lights stay on.
        Updated for issue #4: the delay is ENVIRONMENTAL_EXIT_DELAY_SECONDS (5 s here),
        no longer the activity's timeout.
        """
        monkeypatch.setattr(rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", 5)

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        mock_activity_tracker.get_activity = MagicMock(return_value="movement")

        # Mock condition evaluator: True when dark, False when bright
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # First transition: dark → bright (schedule exit timeout)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)  # Wait for debounce

        # Verify timeout was scheduled
        assert "salon" in rule_engine._exit_timeout_tasks
        initial_call_count = rule_engine.action_executor.execute_actions.call_count

        # Second transition: bright → dark (should cancel exit timeout)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)  # Wait for debounce

        # Verify timeout was cancelled
        assert "salon" not in rule_engine._exit_timeout_tasks

        # Wait to ensure exit actions don't execute
        await asyncio.sleep(3)

        # Verify exit actions were never executed (only enter actions from second transition)
        # The call count should be 1 (for the enter action), not 2
        assert (
            rule_engine.action_executor.execute_actions.call_count
            == initial_call_count + 1
        )

        # Verify the action executed was enter action (turn_on), not exit action (turn_off)
        last_call_actions = rule_engine.action_executor.execute_actions.call_args[0][0]
        assert last_call_actions[0]["service"] == "light.turn_on"

    @pytest.mark.asyncio
    async def test_exit_waits_even_when_activity_has_no_timeout(
        self,
        rule_engine,
        mock_hass,
        mock_activity_tracker,
        mock_area_manager,
        autolight_app_with_exit,
        mock_app_storage,
        monkeypatch,
    ):
        """
        Exit actions wait the exit delay even when the activity has no timeout.

        Rewritten for issue #4: this test used to assert that an activity without
        timeout_seconds turned the lights off at once. The delay no longer comes
        from the activity: it is ENVIRONMENTAL_EXIT_DELAY_SECONDS (1 s here).
        """
        monkeypatch.setattr(rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", 1)

        # Use app with on_exit actions
        mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)

        # Setup activity tracker WITHOUT timeout
        mock_activity_tracker.get_activity = MagicMock(return_value="movement")
        mock_activity_tracker._activities = {
            "movement": {
                "activity_id": "movement",
                "timeout_seconds": 0,  # No timeout
            }
        }

        # Mock condition evaluator: True when dark, False when bright
        async def mock_conditions(conditions, area_id, logic):
            env_state = mock_area_manager.get_area_environmental_state(area_id)
            return env_state.get("is_dark", False)

        rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
            side_effect=mock_conditions
        )
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)

        mock_switch_state = MagicMock()
        mock_switch_state.state = "on"
        mock_hass.states.get = MagicMock(return_value=mock_switch_state)

        # Initial: dark
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": True}
        )

        await rule_engine.async_initialize()

        # Transition: dark → bright (exit scheduled, despite no activity timeout)
        mock_area_manager.get_area_environmental_state = MagicMock(
            return_value={"is_dark": False}
        )

        event = MagicMock()
        event.data = {"entity_id": "sensor.salon_illuminance"}

        rule_engine._async_state_change_handler(event)
        await asyncio.sleep(2.5)  # Wait for debounce

        # Not executed at once: the exit waits its delay
        assert rule_engine.action_executor.execute_actions.call_count == 0
        assert "salon" in rule_engine._exit_timeout_tasks

        await asyncio.sleep(1.5)

        # Executed once the delay is over
        assert rule_engine.action_executor.execute_actions.call_count == 1
        assert "salon" not in rule_engine._exit_timeout_tasks


class _Salon:
    """The mocked salon: its dark state, its reading, and its suspension."""

    SENSOR = "sensor.salon_illuminance"

    def __init__(self, engine: RuleEngine) -> None:
        self.engine = engine
        self.dark = True
        # The sensor has a value; None makes it unavailable
        self.illuminance: float | None = 5.0
        self.suspended: set[str] = set()
        self._state = State(self.SENSOR, "5.0")
        self._readings = 0

    def _event(self) -> MagicMock:
        """A state change of the sensor, with its old and new states.

        Each reading is a new value (the dark state comes from ``dark``), so
        each one is a reading of the area; an unavailable sensor is not.
        """
        if self.illuminance is None:
            new_state = State(self.SENSOR, "unavailable")
        else:
            self._readings += 1
            self.illuminance = 5.0 + self._readings
            new_state = State(self.SENSOR, str(self.illuminance))
        event = MagicMock()
        event.data = {
            "entity_id": self.SENSOR,
            "old_state": self._state,
            "new_state": new_state,
        }
        self._state = new_state
        return event

    async def reading(self, *, dark: bool, exits: bool = True) -> None:
        """Change the dark state through the illuminance sensor, and settle."""
        self.dark = dark
        self.engine._async_state_change_handler(self._event())
        await _settle(self.engine, exits=exits)

    def services(self) -> list[str]:
        """The services called so far, in order."""
        return [
            call.args[0][0]["service"]
            for call in self.engine.action_executor.execute_actions.call_args_list
        ]


class _SlowTurnOff:
    """A light.turn_off that suspends until released, like a slow blocking call."""

    def __init__(self, engine: RuleEngine) -> None:
        self.engine = engine
        self.release = asyncio.Event()
        self.running = asyncio.Event()
        engine.action_executor.execute_actions = AsyncMock(side_effect=self._execute)

    async def _execute(self, actions, area_id, **kwargs) -> bool:
        if actions[0]["service"] == "light.turn_off":
            self.running.set()
            await self.release.wait()
        return True

    async def started(self) -> None:
        """Wait until the exit task is inside its turn-off call."""
        await asyncio.wait_for(self.running.wait(), timeout=1)
        self.task = self.engine._exit_timeout_tasks["salon"]


@pytest.fixture
async def salon(
    rule_engine,
    mock_hass,
    mock_area_manager,
    mock_app_storage,
    autolight_app_with_exit,
    fast_debounce,
):
    """A started engine on a salon that is dark, lights on, someone moving."""
    mock_app_storage.get_app = MagicMock(return_value=autolight_app_with_exit)
    area = _Salon(rule_engine)
    mock_area_manager.get_area_environmental_state = MagicMock(
        side_effect=lambda area_id: {"is_dark": area.dark}
    )
    mock_area_manager.get_area_illuminance = MagicMock(
        side_effect=lambda area_id: area.illuminance
    )
    # The suspension kept the way AreaManager keeps it
    mock_area_manager.suspend_bright_off = MagicMock(side_effect=area.suspended.add)
    mock_area_manager.release_bright_off_suspension = MagicMock(
        side_effect=area.suspended.discard
    )
    mock_area_manager.is_bright_off_suspended = MagicMock(
        side_effect=lambda area_id: area_id in area.suspended
    )

    async def conditions(conditions, area_id, logic):
        return area.dark

    rule_engine.condition_evaluator.evaluate_conditions = AsyncMock(
        side_effect=conditions
    )
    rule_engine.action_executor.execute_actions = AsyncMock(return_value=True)
    switch = MagicMock()
    switch.state = "on"
    mock_hass.states.get = MagicMock(return_value=switch)

    await rule_engine.async_initialize()
    yield area

    for task in list(rule_engine._exit_timeout_tasks.values()):
        task.cancel()


class TestBrightnessExitAndSelfCorrection:
    """Issue #4 in the rule engine: the brightness exit and the self-correction."""

    def test_internal_constants(self):
        """5 minutes before turning off; 2 minutes before a bright reading counts.

        No time window for a dark reading: it judges the turn-off at any time.
        """
        assert ENVIRONMENTAL_EXIT_DELAY_SECONDS == 300
        assert BRIGHT_OFF_SETTLE_SECONDS == 120
        assert not hasattr(rule_engine_module, "BRIGHT_OFF_RETRY_WINDOW_SECONDS")

    def test_both_copies_of_the_engine_exit_at_once_in_tests(self):
        """The no_exit_delay fixture reaches the copy each test imports."""
        for name in RULE_ENGINE_MODULES:
            module = importlib.import_module(name)
            assert module.ENVIRONMENTAL_EXIT_DELAY_SECONDS == 0, name

    async def test_dark_first_reading_suspends_however_late(
        self, salon, rule_engine, freezer
    ):
        """Dark at the first reading after a turn-off, 10 minutes later: suspended.

        Decisions of 2026-11-09: a dark reading judges the turn-off whatever the
        elapsed time; only a bright one waits for BRIGHT_OFF_SETTLE_SECONDS.
        """
        await salon.reading(dark=False)
        assert salon.services() == ["light.turn_off"]
        freezer.tick(timedelta(minutes=10))

        await salon.reading(dark=True)

        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert salon.suspended == {"salon"}
        assert rule_engine._bright_off_pending == {}

    async def test_bright_first_reading_clears_the_marker(
        self, salon, rule_engine, freezer
    ):
        """A bright reading 2 minutes after the call: the turn-off was right.

        A later dark is dusk, not the lamps.
        """
        await salon.reading(dark=False)
        assert "salon" in rule_engine._bright_off_pending
        freezer.tick(timedelta(seconds=BRIGHT_OFF_SETTLE_SECONDS + 1))

        await salon.reading(dark=False)  # the first reading that counts
        assert rule_engine._bright_off_pending == {}

        await salon.reading(dark=True)

        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert salon.suspended == set()

    async def test_bright_reading_while_the_lamps_settle_does_not_count(
        self, salon, rule_engine, freezer
    ):
        """Bright again within 2 minutes of the call: lamps fading, a late sensor.

        Decision of 2026-11-09: that reading does not judge the turn-off; the
        dark one that follows still does.
        """
        await salon.reading(dark=False)
        freezer.tick(timedelta(seconds=BRIGHT_OFF_SETTLE_SECONDS - 10))

        await salon.reading(dark=False)
        assert "salon" in rule_engine._bright_off_pending

        await salon.reading(dark=True)

        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert salon.suspended == {"salon"}
        assert rule_engine._bright_off_pending == {}

    async def test_an_unavailable_sensor_is_not_a_reading(self, salon, rule_engine):
        """An event without a value leaves the turn-off waiting for a real reading."""
        await salon.reading(dark=False)
        salon.illuminance = None

        await salon.reading(dark=False)
        assert "salon" in rule_engine._bright_off_pending

        salon.illuminance = 3.0
        await salon.reading(dark=True)
        assert salon.suspended == {"salon"}

    async def test_an_empty_area_clears_the_marker(
        self, salon, rule_engine, mock_activity_tracker
    ):
        """Empty between the turn-off and the reading: the next dark is a new visit."""
        await salon.reading(dark=False)
        mock_activity_tracker.async_evaluate_activity = AsyncMock(return_value="empty")
        await rule_engine._async_evaluate_and_execute("salon")
        assert rule_engine._bright_off_pending == {}

        await salon.reading(dark=True)  # someone back, the room is dark

        assert salon.services()[-1] == "light.turn_on"
        assert salon.suspended == set()

    async def test_dark_reading_during_a_slow_turn_off_suspends(
        self, salon, rule_engine
    ):
        """The sensor drops while light.turn_off still runs (blocking call).

        The marker is set before the call: the drop is the first reading. The
        evaluation of that reading cancels the exit task in the middle of its call,
        so nothing written after the call could have told the self-correction.
        """
        turn_off = _SlowTurnOff(rule_engine)

        await salon.reading(dark=False, exits=False)
        await turn_off.started()
        await salon.reading(dark=True, exits=False)
        await asyncio.gather(turn_off.task, return_exceptions=True)

        assert salon.suspended == {"salon"}
        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert turn_off.task.cancelled()
        assert rule_engine._bright_off_pending == {}

    async def test_bright_reading_during_the_turn_off_call_does_not_count(
        self, salon, rule_engine
    ):
        """A bright report during the call may be the lamps still on: not counted."""
        turn_off = _SlowTurnOff(rule_engine)

        await salon.reading(dark=False, exits=False)
        await turn_off.started()
        await salon.reading(dark=False, exits=False)
        assert rule_engine._bright_off_pending == {"salon": None}

        turn_off.release.set()
        await turn_off.task
        assert rule_engine._bright_off_pending["salon"] is not None

        await salon.reading(dark=True)
        assert salon.suspended == {"salon"}

    async def test_failed_turn_off_still_waits_for_its_first_reading(
        self, salon, rule_engine
    ):
        """One bulb that fails makes the call fail; the others may have gone off.

        ActionExecutor turns a service error into False: the marker stays, and a
        dark first reading still suspends.
        """

        async def execute(actions, area_id, **kwargs):
            return actions[0]["service"] != "light.turn_off"

        rule_engine.action_executor.execute_actions = AsyncMock(side_effect=execute)

        await salon.reading(dark=False)
        assert rule_engine._stats["successful_executions"] == 0
        assert "salon" in rule_engine._bright_off_pending

        await salon.reading(dark=True)

        assert salon.suspended == {"salon"}
        assert salon.services() == ["light.turn_off", "light.turn_on"]

    async def test_cancelled_turn_off_keeps_the_marker(self, salon, rule_engine):
        """A turn-off cancelled during its call (shutdown) may have turned lights off."""
        turn_off = _SlowTurnOff(rule_engine)

        await salon.reading(dark=False, exits=False)
        await turn_off.started()
        turn_off.task.cancel()
        await asyncio.gather(turn_off.task, return_exceptions=True)

        assert rule_engine._bright_off_pending["salon"] is not None

    async def test_dark_without_brightness_turn_off_does_not_suspend(
        self, salon, rule_engine, mock_area_manager
    ):
        """Dusk in a bright area whose lights were never turned off for brightness."""
        salon.dark = False
        rule_engine._previous_env_state["salon"] = {"is_dark": False}

        await salon.reading(dark=True)

        assert salon.services() == ["light.turn_on"]
        mock_area_manager.suspend_bright_off.assert_not_called()

    @pytest.mark.parametrize(
        ("activity", "released"),
        [
            pytest.param("empty", True, id="empty"),
            pytest.param("movement", False, id="movement"),
        ],
    )
    async def test_only_an_empty_area_releases_the_suspension(
        self,
        salon,
        rule_engine,
        mock_activity_tracker,
        mock_area_manager,
        activity,
        released,
    ):
        """The suspension lasts until the area is empty."""
        mock_activity_tracker.async_evaluate_activity = AsyncMock(return_value=activity)

        await rule_engine._async_evaluate_and_execute("salon")

        assert mock_area_manager.release_bright_off_suspension.called is released
        if released:
            mock_area_manager.release_bright_off_suspension.assert_called_once_with(
                "salon"
            )

    async def _dropout_and_back(self, salon) -> None:
        """The sensor drops out (the sun alone says day), then reads dark again."""
        salon.illuminance = None
        await salon.reading(dark=False)
        salon.illuminance = 64.0
        await salon.reading(dark=True)

    async def test_self_correction_bypasses_the_cooldown_once(self, salon, rule_engine):
        """Only the turn-on of the reading that suspended bypasses the cooldown.

        A sensor that drops out and comes back during the suspension makes a new
        dark transition: it obeys the enter cooldown like any other.
        """
        rule_engine._update_environmental_cooldown("salon", "enter")
        await salon.reading(dark=False)
        await salon.reading(dark=True)  # the self-correction
        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert salon.suspended == {"salon"}

        await self._dropout_and_back(salon)

        assert salon.services() == ["light.turn_off", "light.turn_on"]
        assert rule_engine._stats["cooldown_blocks"] == 1
        assert rule_engine._self_correction_due == set()

    async def test_failed_self_correction_stays_due(self, salon, rule_engine):
        """A self-correction whose turn-on fails still bypasses the next time."""
        failures = iter([False])

        async def execute(actions, area_id, **kwargs):
            if actions[0]["service"] == "light.turn_on":
                return next(failures, True)
            return True

        rule_engine.action_executor.execute_actions = AsyncMock(side_effect=execute)
        rule_engine._update_environmental_cooldown("salon", "enter")
        await salon.reading(dark=False)
        await salon.reading(dark=True)  # the self-correction, which fails
        assert rule_engine._self_correction_due == {"salon"}

        await self._dropout_and_back(salon)

        assert salon.services() == ["light.turn_off", "light.turn_on", "light.turn_on"]
        assert rule_engine._stats["cooldown_blocks"] == 0
        assert rule_engine._self_correction_due == set()

    async def test_an_empty_area_drops_a_due_self_correction(
        self, salon, rule_engine, mock_activity_tracker
    ):
        """The next visit starts without the bypass, even if the empty action fails."""
        rule_engine._self_correction_due.add("salon")
        rule_engine.action_executor.execute_actions = AsyncMock(return_value=False)
        mock_activity_tracker.async_evaluate_activity = AsyncMock(return_value="empty")

        await rule_engine._async_evaluate_and_execute("salon")

        assert rule_engine._self_correction_due == set()

    async def test_dark_again_during_enter_cooldown_cancels_pending_exit(
        self, salon, rule_engine, monkeypatch
    ):
        """A dark reading cancels a pending turn-off even when the turn-on is skipped.

        The lights were just turned on for darkness, so the enter cooldown skips
        the turn-on; the pending exit must still go, or it would turn the lights
        off in the dark 5 minutes later.
        """
        monkeypatch.setattr(rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", 30)
        rule_engine._update_environmental_cooldown("salon", "enter")

        await salon.reading(dark=False, exits=False)
        assert "salon" in rule_engine._exit_timeout_tasks

        await salon.reading(dark=True, exits=False)

        assert rule_engine._stats["cooldown_blocks"] == 1
        assert "salon" not in rule_engine._exit_timeout_tasks
        assert salon.services() == []

    async def test_exit_not_blocked_by_exit_cooldown(self, salon, rule_engine):
        """An exit right after another one still runs (issue #4, cause 4).

        A transition is recorded when it is detected: an exit skipped for the
        cooldown was never retried, and the lights stayed on in a bright area.
        """
        rule_engine._update_environmental_cooldown("salon", "exit")
        assert not rule_engine._check_environmental_cooldown("salon", "exit")

        await salon.reading(dark=False)

        assert salon.services() == ["light.turn_off"]

    @pytest.mark.parametrize(
        ("illuminance", "services"),
        [
            pytest.param(None, [], id="no-sensor"),
            pytest.param(300.0, ["light.turn_off"], id="sensor"),
        ],
    )
    async def test_no_brightness_exit_without_illuminance_sensor(
        self, salon, rule_engine, mock_area_manager, illuminance, services
    ):
        """Without an illuminance sensor the sun alone never turns the lights off."""
        mock_area_manager.get_area_illuminance = MagicMock(return_value=illuminance)

        await salon.reading(dark=False)

        assert salon.services() == services
        assert "salon" not in rule_engine._exit_timeout_tasks


class TestPendingExitEnds:
    """A pending brightness turn-off ends with the engine, the area and the switch.

    Each case runs the real exit timer (a short delay) and waits past it: the
    turn-off must not happen up to 5 minutes after automation was stopped.
    """

    DELAY = 0.05

    @pytest.fixture(autouse=True)
    def short_exit_delay(self, monkeypatch):
        """An exit delay short enough to wait past it."""
        monkeypatch.setattr(
            rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", self.DELAY
        )

    async def _past_the_delay(self) -> None:
        await asyncio.sleep(self.DELAY * 4)

    async def test_shutdown_cancels_every_pending_exit(self, salon, rule_engine):
        """An options reload shuts the engine down: its exits go with it."""
        await salon.reading(dark=False, exits=False)
        task = rule_engine._exit_timeout_tasks["salon"]

        await rule_engine.async_shutdown()
        await self._past_the_delay()

        assert task.cancelled()
        assert rule_engine._exit_timeout_tasks == {}
        assert salon.services() == []

    async def test_disable_area_cancels_its_pending_exit_only(self, salon, rule_engine):
        """Disabling one area cancels its exit and leaves another area's alone."""
        await salon.reading(dark=False, exits=False)
        rule_engine._assignments["cuisine"] = {
            "area_id": "cuisine",
            "app_id": "autolight",
            "enabled": True,
        }
        on_exit = [{"service": "light.turn_off", "domain": "light", "area": "current"}]
        rule_engine._schedule_exit_action_timeout(
            "cuisine", on_exit, self.DELAY, "movement"
        )
        cuisine = rule_engine._exit_timeout_tasks["cuisine"]

        await rule_engine.disable_area("salon")
        await self._past_the_delay()

        assert "salon" not in rule_engine._exit_timeout_tasks
        calls = rule_engine.action_executor.execute_actions.call_args_list
        assert [call.args[1] for call in calls] == ["cuisine"]
        assert cuisine.done() and not cuisine.cancelled()

    async def test_switch_turned_off_before_expiry_keeps_the_lights(
        self, salon, rule_engine, mock_hass
    ):
        """The lighting switch turned off during the delay: no turn-off at expiry."""
        await salon.reading(dark=False, exits=False)
        mock_hass.states.get.return_value.state = "off"

        await self._past_the_delay()

        assert salon.services() == []
        assert rule_engine._exit_timeout_tasks == {}
        assert rule_engine._bright_off_pending == {}

    async def test_switch_still_on_at_expiry_turns_off(self, salon, rule_engine):
        """The counterpart: the switch on, the exit runs after the delay."""
        await salon.reading(dark=False, exits=False)

        await self._past_the_delay()

        assert salon.services() == ["light.turn_off"]
        assert rule_engine._exit_timeout_tasks == {}
