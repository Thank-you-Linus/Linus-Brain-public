"""
Rule Engine for Linus Brain automation system.

Orchestrates local automation with app-based architecture:
- Dynamic activity evaluation
- App assignment management
- Condition evaluation
- Action execution
- Cooldown protection
- Enter actions run once per entry of an activity (issue #43)
- A light turned off by hand suspends the area until it is empty (issue #49)
- Offline-first architecture
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import (
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import area_registry
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..const import (
    ACTIVITY_EMPTY,
    BRIGHT_OFF_SETTLE_SECONDS,
    DEFAULT_TURN_ON_BRIGHTNESS_PCT,
    ENVIRONMENTAL_EXIT_DELAY_SECONDS,
)
from . import lighting_settings
from .action_executor import ActionExecutor
from .app_storage import AppStorage
from .condition_evaluator import ConditionEvaluator
from .entity_resolver import EntityResolver

_LOGGER = logging.getLogger(__name__)

COOLDOWN_SECONDS = 30
# Default minimum delay (seconds) between two turn-ons caused by darkness
DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL = 30
DEBOUNCE_SECONDS = 2


class RuleEngine:
    """
    App-based automation engine.

    Manages per-area app assignments with:
    - Dynamic activity evaluation
    - Dynamic listeners on referenced entities
    - Condition evaluation with AND/OR logic
    - Action execution via service calls
    - Cooldown and debounce protection
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        activity_tracker=None,
        app_storage=None,
        area_manager=None,
        feature_flag_manager=None,
    ) -> None:
        """
        Initialize the rule engine.

        Args:
            hass: Home Assistant instance
            entry_id: Config entry ID
            activity_tracker: ActivityTracker instance for activity-based automation
            app_storage: AppStorage instance (shared from coordinator)
            area_manager: AreaManager instance for entity lookup
        """
        self.hass = hass
        self.entry_id = entry_id
        self.activity_tracker = activity_tracker
        self.area_manager = area_manager
        self.feature_flag_manager = feature_flag_manager

        self.app_storage = app_storage if app_storage else AppStorage(hass)
        self.entity_resolver = EntityResolver(hass)
        self.condition_evaluator = ConditionEvaluator(
            hass, self.entity_resolver, activity_tracker, area_manager
        )
        self.action_executor = ActionExecutor(hass, self.entity_resolver)

        self._assignments: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, list[Any]] = {}
        self._last_triggered: dict[str, datetime] = {}
        self._debounce_tasks: dict[str, asyncio.Task] = {}
        self._last_actions: dict[str, dict[str, Any]] = {}

        # Entry into a transition state whose actions already ran (once per entry)
        # Format: {area_id: activity_start}
        self._transition_runs: dict[str, datetime] = {}

        # Last enter actions run in an activity that is not a transition state
        # (issue #43): its entry and its actions. A reading or an event that
        # changes nothing replays them no more, and neither does an activity of
        # the same presence (movement then occupied) with the same actions.
        # Forgotten when the area goes through empty or a transition state.
        # Format: {area_id: (activity_start, actions)}
        self._enter_runs: dict[str, tuple[datetime, list[dict[str, Any]]]] = {}

        # Environmental state tracking for transition detection
        # Format: {area_id: {"is_dark": bool}}
        self._previous_env_state: dict[str, dict[str, bool]] = {}

        # Last environmental actions. "enter" (lights on for darkness) sets the enter
        # cooldown, environmental_check_interval. "exit" (lights off for brightness)
        # is only a record: no cooldown reads it, and the self-correction uses
        # _bright_off_pending (issue #4)
        # Format: {area_id: {"enter": datetime, "exit": datetime}}
        self._last_environmental_action: dict[str, dict[str, datetime]] = {}

        # Exit action timeout tracking
        # Tracks pending exit action timeouts for environmental transitions
        # Format: {area_id: asyncio.Task}
        self._exit_timeout_tasks: dict[str, asyncio.Task] = {}

        # Exit timeout metadata for calculating remaining time
        # Format: {area_id: {"start_time": datetime, "duration": float}}
        self._exit_timeout_metadata: dict[str, dict[str, Any]] = {}

        # Brightness turn-offs waiting for an illuminance reading that judges them
        # (issue #4, decisions of 2026-11-09): a dark reading means the lamps lit
        # the sensor. The value is when a bright reading starts to count: None
        # while the turn-off call runs, its end + BRIGHT_OFF_SETTLE_SECONDS after.
        # Format: {area_id: datetime | None}
        self._bright_off_pending: dict[str, datetime | None] = {}

        # Areas whose next turn-on for darkness is the self-correction: that one
        # turn-on bypasses the enter cooldown. Format: {area_id}
        self._self_correction_due: set[str] = set()

        self._stats = {
            "total_triggers": 0,
            "successful_executions": 0,
            "failed_executions": 0,
            "cooldown_blocks": 0,
        }

    async def async_initialize(self) -> None:
        """
        Initialize the rule engine.

        Loads apps/assignments from AppStorage and registers listeners.
        Creates default automatic_lighting assignments for all areas only while
        they were never created (no file, or a file without the
        assignments_initialized marker), or when the file was unreadable. A
        loaded file whose defaults were created keeps its assignments as they
        are, even when none is left (TK-930).
        """
        _LOGGER.info("Initializing rule engine")

        if self.activity_tracker:
            await self.activity_tracker.async_initialize()
            _LOGGER.info("ActivityTracker initialized")

        self._assignments = self.app_storage.get_assignments()

        # Compared to "loaded" so that a storage double without a load state
        # keeps the former behaviour (defaults created when empty)
        load_state = self.app_storage.load_state
        initialized = (
            load_state == "loaded" and self.app_storage.is_assignments_initialized()
        )
        if load_state == "unreadable":
            _LOGGER.error(
                "Assignment storage unreadable, recreating default assignments"
            )
            await self._ensure_default_assignments()
        elif not initialized and not self._assignments:
            _LOGGER.info(
                "No assignment storage found (first installation), "
                "creating default assignments"
            )
            await self._ensure_default_assignments()

        for area_id in self._assignments:
            assignment = self._assignments[area_id]
            if assignment.get("enabled", True):
                await self.enable_area(area_id)

        _LOGGER.info(
            f"Rule engine initialized: {len(self._assignments)} assignments, "
            "initialized"
        )

    async def async_shutdown(self) -> None:
        """
        Shutdown the rule engine.

        Removes all listeners and cancels pending tasks.
        """
        _LOGGER.info("Shutting down rule engine")

        for area_id in self._assignments:
            await self.disable_area(area_id)

        for task in self._debounce_tasks.values():
            if not task.done():
                task.cancel()

        self._debounce_tasks.clear()

        # A pending brightness turn-off must not outlive the engine (an options
        # reload builds a new one): it would turn the lights off up to 5 min later
        for area_id in list(self._exit_timeout_tasks):
            self._cancel_exit_action_timeout(area_id)

    async def _ensure_default_assignments(self) -> None:
        """
        Ensure all areas have app assignments.

        Creates default automatic_lighting assignments for areas without assignments.
        Also ensures the automatic_lighting app exists in storage (loads fallback if needed).
        Uses cloud-first strategy: tries Supabase first, then local storage.
        """
        try:
            area_reg = area_registry.async_get(self.hass)
            areas = area_reg.async_list_areas()

            if not areas:
                _LOGGER.info("No areas found, skipping default assignment creation")
                return

            # Ensure automatic_lighting app AND required activities exist
            # This handles the case where cloud returns empty but user has areas with entities
            app = self.app_storage.get_app("automatic_lighting")
            if not app:
                _LOGGER.info(
                    "automatic_lighting app not found in storage, loading fallback app and activities"
                )
                from ..const import DEFAULT_ACTIVITY_TYPES, DEFAULT_AUTOLIGHT_APP

                # Load default app
                self.app_storage.set_app("automatic_lighting", DEFAULT_AUTOLIGHT_APP)

                # Ensure required activities exist (movement, inactive, empty)
                for activity_id in ["movement", "inactive", "empty"]:
                    if (
                        not self.app_storage.get_activity(activity_id)
                        and activity_id in DEFAULT_ACTIVITY_TYPES
                    ):
                        self.app_storage.set_activity(
                            activity_id, DEFAULT_ACTIVITY_TYPES[activity_id]
                        )

                await self.app_storage.async_save()
                _LOGGER.info(
                    "Loaded fallback: 1 app (automatic_lighting) + 3 activities (movement, inactive, empty)"
                )

            from ..const import DOMAIN

            entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry_id, {})
            coordinator = entry_data.get("coordinator")

            created_count = 0
            for area in areas:
                if area.id in self._assignments:
                    continue

                assignment_data = {
                    "area_id": area.id,
                    "app_id": "automatic_lighting",
                    "enabled": True,
                    "created_at": dt_util.utcnow().isoformat(),
                    "is_default": True,
                }

                # NOTE: Cloud assignment sync is disabled until save_area_assignment is implemented
                # Assignments are managed locally via switches and stored in app_storage
                if coordinator and False:  # noqa: SIM223  # Disabled for now
                    try:
                        instance_id = await coordinator.get_or_create_instance_id()
                        await coordinator.supabase_client.save_area_assignment(
                            instance_id=instance_id,
                            area_id=area.id,
                            app_id="automatic_lighting",
                            enabled=True,
                        )
                        _LOGGER.debug(
                            f"Created cloud assignment for area {area.id}: automatic_lighting"
                        )
                    except Exception as err:
                        _LOGGER.warning(
                            f"Failed to create cloud assignment for {area.id}: {err}"
                        )

                self.app_storage.set_assignment(area.id, assignment_data)
                self._assignments[area.id] = assignment_data
                created_count += 1

            # Saved with the defaults: they are not created again at next load
            self.app_storage.mark_assignments_initialized()
            await self.app_storage.async_save()
            _LOGGER.info(
                f"Created {created_count} default automatic_lighting assignments"
            )

        except Exception as err:
            _LOGGER.error(f"Failed to create default assignments: {err}")

    def _get_area_presence_entities(self, area_id: str) -> set[str]:
        """
        Get all presence detection entities for an area.

        Uses dynamic get_presence_detection_domains() to find:
        - binary_sensor.motion
        - binary_sensor.presence
        - binary_sensor.occupancy
        - media_player (any)
        - Plus any domains from activity detection_conditions

        Args:
            area_id: Area ID

        Returns:
            Set of entity IDs
        """
        from .area_manager import get_presence_detection_domains

        entities: set[str] = set()

        if not self.area_manager:
            _LOGGER.warning("No area_manager available for presence entity lookup")
            return entities

        presence_domains = get_presence_detection_domains()
        for domain, device_classes in presence_domains.items():
            if not device_classes:
                domain_entities = self.area_manager.get_area_entities(
                    area_id, domain=domain
                )
                entities.update(domain_entities)
            else:
                for device_class in device_classes:
                    class_entities = self.area_manager.get_area_entities(
                        area_id, domain=domain, device_class=device_class
                    )
                    entities.update(class_entities)

        return entities

    def _get_area_environmental_entities(self, area_id: str) -> set[str]:
        """
        Get all environmental entities for an area that affect area_state conditions.

        Returns entities used in get_area_environmental_state():
        - sensor.illuminance (all illuminance sensors in area)
        - sun.sun (global sun entity)

        Args:
            area_id: Area ID

        Returns:
            Set of entity IDs
        """
        entities: set[str] = set()

        if not self.area_manager:
            _LOGGER.warning("No area_manager available for environmental entity lookup")
            return entities

        # Get illuminance sensors in the area
        illuminance_sensors = self.area_manager.get_area_entities(
            area_id, domain="sensor", device_class="illuminance"
        )
        entities.update(illuminance_sensors)

        # Add sun.sun entity (used for sun elevation)
        sun_state = self.hass.states.get("sun.sun")
        if sun_state:
            entities.add("sun.sun")

        return entities

    def _has_area_state_condition(self, conditions: list[dict[str, Any]]) -> bool:
        """
        Check if conditions list contains any area_state condition.

        Recursively searches through nested and/or conditions.

        Args:
            conditions: List of condition dictionaries

        Returns:
            True if any area_state condition found
        """
        for condition in conditions:
            condition_type = condition.get("condition")

            if condition_type == "area_state":
                return True

            if condition_type in ["and", "or"]:
                nested_conditions = condition.get("conditions", [])
                if self._has_area_state_condition(nested_conditions):
                    return True

        return False

    def _has_lux_condition(self, conditions: list[dict[str, Any]]) -> bool:
        """
        Check if conditions list contains any lux-based area_state condition.

        Recursively searches through nested and/or conditions for is_dark checks.

        Args:
            conditions: List of condition dictionaries

        Returns:
            True if any is_dark area_state condition found
        """
        for condition in conditions:
            condition_type = condition.get("condition")

            if condition_type == "area_state":
                # Check if this is a lux-based condition (is_dark)
                state_attr = condition.get("state") or condition.get("attribute")
                if state_attr == "is_dark":
                    return True

            if condition_type in ["and", "or"]:
                nested_conditions = condition.get("conditions", [])
                if self._has_lux_condition(nested_conditions):
                    return True

        return False

    def _get_current_environmental_state(self, area_id: str) -> dict[str, bool]:
        """
        Get current environmental state for an area.

        Uses area_manager.get_area_environmental_state() to compute:
        - is_dark: dark by illuminance (below the darkness threshold option,
          default 20 lx; while a light of the area is on, bright again only above
          that threshold + the area's learned brightness margin, or the app's,
          default 130 lx) or sun elevation < 3° (sun only with the sun
          elevation option)

        Args:
            area_id: Area ID

        Returns:
            Dictionary with is_dark boolean value
        """
        if not self.area_manager:
            return {"is_dark": False}

        env_state = self.area_manager.get_area_environmental_state(area_id)
        return {
            "is_dark": env_state.get("is_dark", False),
        }

    def _is_illuminance_reading(
        self, area_id: str, event: Event[EventStateChangedData]
    ) -> bool:
        """Tell whether a state change is a new illuminance reading of the area.

        One of the area's illuminance sensors (not the sun) has a new numeric
        value. An unavailable sensor says nothing about the room, and neither
        does an event whose value did not change: an attribute-only update
        (Zigbee2MQTT attributes, a sensor that repeats its last lux with every
        motion message) would otherwise pass for a reading that judges a
        brightness turn-off.
        """
        if not self.area_manager:
            return False
        sensors = self.area_manager.get_area_entities(
            area_id, domain="sensor", device_class="illuminance"
        )
        if event.data.get("entity_id") not in sensors:
            return False
        new_state = event.data.get("new_state")
        if new_state is None:
            return False
        try:
            float(new_state.state)
        except (TypeError, ValueError):
            return False
        old_state = event.data.get("old_state")
        return old_state is None or old_state.state != new_state.state

    def _judge_bright_off_by_reading(self, area_id: str, is_dark: bool) -> bool:
        """Let the readings after a brightness turn-off judge it (issue #4).

        Decisions of 2026-11-09: a dark reading, however late, as long as the area
        has not been empty in between, means the lamps lit the sensor.
        The area is suspended: dark until it is empty, so the lights come back on
        and brightness no longer turns them off. A bright reading means the
        turn-off was right, and the marker goes, but only from
        BRIGHT_OFF_SETTLE_SECONDS after the call ended: during the call and just
        after, it may still be the lamps' light (lamps fading out, a group whose
        bulbs report one by one, a late report), so it is not counted.

        Returns True when this reading suspended the area.
        """
        if area_id not in self._bright_off_pending or not self.area_manager:
            return False
        if is_dark:
            del self._bright_off_pending[area_id]
            _LOGGER.info(
                f"Environmental transition for {area_id}: dark after a brightness "
                f"turn-off, brightness will not turn the lights off until the area "
                f"is empty"
            )
            self.area_manager.suspend_bright_off(area_id)
            self._self_correction_due.add(area_id)
            return True
        counts_from = self._bright_off_pending[area_id]
        if counts_from is not None and dt_util.utcnow() >= counts_from:
            del self._bright_off_pending[area_id]
        return False

    def _detect_environmental_transition(
        self, area_id: str, current_state: dict[str, bool]
    ) -> str | None:
        """
        Detect environmental state transitions.

        Compares current state to previous state and returns transition type:
        - "became_dark": is_dark changed from False to True
        - "became_bright": is_dark changed from True to False

        Args:
            area_id: Area ID
            current_state: Current environmental state {"is_dark": bool}

        Returns:
            Transition type string or None if no transition detected
        """
        previous_state = self._previous_env_state.get(area_id)

        if previous_state is None:
            # First time seeing this area, no transition
            return None

        # Check for darkness transition
        if not previous_state.get("is_dark") and current_state.get("is_dark"):
            return "became_dark"

        # Check for brightness transition
        if previous_state.get("is_dark") and not current_state.get("is_dark"):
            return "became_bright"

        return None

    async def enable_area(self, area_id: str) -> None:
        """
        Enable automation for an area.

        Registers listeners on:
        1. Presence detection entities (motion, occupancy, media_player)
        2. Entities referenced in activity_actions conditions
        3. Environmental entities (illuminance, sun) when area_state conditions are used

        Args:
            area_id: Area ID
        """
        if area_id not in self._assignments:
            _LOGGER.warning(f"No assignment found for area: {area_id}")
            return

        # Areas are always "enabled" for activities, feature flags control app execution
        _LOGGER.debug(f"Enabling area {area_id} for activity tracking")

        assignment = self._assignments[area_id]
        app_id = assignment.get("app_id")

        if not app_id:
            _LOGGER.warning(f"No app_id in assignment for area {area_id}")
            return

        app = self.app_storage.get_app(app_id)
        if not app:
            _LOGGER.warning(f"App {app_id} not found for area {area_id}")
            return

        all_entities = set()

        presence_entities = self._get_area_presence_entities(area_id)
        all_entities.update(presence_entities)

        # Check if app uses area_state conditions
        uses_area_state = False
        activity_actions = app.get("activity_actions", {})
        if activity_actions:
            for action_config in activity_actions.values():
                conditions = action_config.get("conditions", [])

                # Check if any condition uses area_state
                if self._has_area_state_condition(conditions):
                    uses_area_state = True

                condition_entities = self.condition_evaluator.get_referenced_entities(
                    conditions, area_id
                )
                all_entities.update(condition_entities)

        # If app uses area_state conditions, track environmental entities
        environmental_entities = set()
        if uses_area_state:
            environmental_entities = self._get_area_environmental_entities(area_id)
            all_entities.update(environmental_entities)

        if not all_entities:
            _LOGGER.warning(
                f"No entities to track for area {area_id} - "
                f"no presence entities and no condition entities found"
            )
            return

        listeners = []
        for entity_id in all_entities:
            listener = async_track_state_change_event(
                self.hass,
                [entity_id],
                self._async_state_change_handler,
            )
            listeners.append(listener)

        self._listeners[area_id] = listeners

        # Initialize environmental state cache for areas using area_state conditions
        if uses_area_state:
            self._previous_env_state[area_id] = self._get_current_environmental_state(
                area_id
            )
            _LOGGER.debug(
                f"Initialized environmental state cache for {area_id}: "
                f"{self._previous_env_state[area_id]}"
            )

        condition_count = len(all_entities - presence_entities - environmental_entities)
        env_count = len(environmental_entities)

        _LOGGER.info(
            f"Enabled automation for {area_id} (app: {app_id}): "
            f"tracking {len(presence_entities)} presence + "
            f"{condition_count} condition + "
            f"{env_count} environmental = {len(all_entities)} total entities"
        )

    def forget_entry(self, area_id: str) -> None:
        """Forget that the area's entry actions ran for the current presence.

        The next evaluation plays them again (the area's switch turned back on).
        """
        self._enter_runs.pop(area_id, None)

    async def disable_area(self, area_id: str) -> None:
        """
        Disable automation for an area.

        Removes all listeners for the area, clears environmental state cache and
        cancels a pending brightness turn-off.

        Args:
            area_id: Area ID
        """
        for listener in self._listeners.get(area_id, []):
            listener()

        self._listeners.pop(area_id, None)
        self._previous_env_state.pop(area_id, None)
        self._enter_runs.pop(area_id, None)
        self._cancel_exit_action_timeout(area_id)

        _LOGGER.info(f"Disabled automation for area: {area_id}")

    @callback
    def handle_light_change(
        self,
        entity_id: str,
        area_id: str,
        new_state: State,
        old_state: State | None,
        context: Context | None,
    ) -> bool:
        """
        Suspend an area whose light was turned off by someone else (issue #49).

        A light of an occupied area going from on to off suspends the automatic
        turn-on and dimming of the whole area until it is empty, unless Linus
        Brain made the change: its own Context, as id or parent. Home Assistant
        keeps that Context on a light an integration reports up to
        CONTEXT_RECENT_TIME_SECONDS (5 s) after the call; a report later than
        that carries a fresh Context and counts as external (no time guard,
        decision of Julien, 2026-12-22). A group (a light whose state lists its
        members) never decides: Linus Dashboard's group recomputes its state
        with a fresh Context after Linus Brain turns its members off. A group
        turned off by hand passes the caller's Context to its members: the area
        is suspended once, by the first of them.

        Args:
            entity_id: The light entity ID
            area_id: The area the light belongs to
            new_state: New state of the light
            old_state: Previous state of the light (may be None)
            context: Context of the state change event

        Returns:
            True if this change suspended the area
        """
        if old_state is None or old_state.state != STATE_ON:
            return False
        if new_state.state != STATE_OFF:
            return False
        if new_state.attributes.get("entity_id"):
            # A group: its members decide. One turned off by hand passes the
            # caller's Context to its members; one that follows its members
            # (Linus Dashboard's group, never called by Linus Brain when all its
            # members are targeted) writes its state with a fresh Context
            return False
        if not self.area_manager or not self.activity_tracker:
            return False
        if self._manual_off_suspended(area_id):
            return False
        app_id = self._assignments.get(area_id, {}).get("app_id")
        if not app_id or not self._feature_switch_on(area_id, app_id):
            return False
        if self.activity_tracker.get_activity(area_id) == ACTIVITY_EMPTY:
            return False
        if self.action_executor.is_own_context(context):
            return False

        self.area_manager.suspend_manual_off(area_id)
        # A brightness turn-off waiting for its delay has nothing left to do
        self._cancel_exit_action_timeout(area_id)
        _LOGGER.info(
            f"{entity_id} turned off by hand in {area_id}: automatic lighting "
            f"suspended until the area is empty"
        )
        return True

    def _manual_off_suspended(self, area_id: str) -> bool:
        """Tell whether a manual turn-off suspends the area (issue #49)."""
        return (
            self.area_manager is not None
            and self.area_manager.is_manual_off_suspended(area_id) is True
        )

    @callback
    def _async_state_change_handler(self, event: Event[EventStateChangedData]) -> None:
        """
        Handle entity state change events.

        Debounces and schedules condition evaluation for:
        1. Presence entities (trigger activity re-evaluation)
        2. Condition entities (trigger condition re-evaluation)
        3. Environmental entities (trigger area_state re-evaluation)

        Args:
            event: State change event
        """
        entity_id = event.data.get("entity_id")
        if not entity_id:
            return

        affected_areas = []
        for area_id in self._assignments:
            assignment = self._assignments.get(area_id, {})
            app_id = assignment.get("app_id")

            if not app_id:
                continue

            app = self.app_storage.get_app(app_id)
            if not app:
                continue

            # Check if entity is tracked for this area
            is_tracked = False

            # Check presence entities
            presence_entities = self._get_area_presence_entities(area_id)
            if entity_id in presence_entities:
                is_tracked = True

            # Check condition entities
            if not is_tracked:
                activity_actions = app.get("activity_actions", {})
                if activity_actions:
                    for action_config in activity_actions.values():
                        conditions = action_config.get("conditions", [])
                        condition_entities = (
                            self.condition_evaluator.get_referenced_entities(
                                conditions, area_id
                            )
                        )
                        if entity_id in condition_entities:
                            is_tracked = True
                            break

            # Check environmental entities (for area_state conditions)
            if not is_tracked:
                environmental_entities = self._get_area_environmental_entities(area_id)
                if entity_id in environmental_entities:
                    is_tracked = True

            if is_tracked:
                affected_areas.append(area_id)

        for area_id in affected_areas:
            # Check if this is an environmental entity triggering a state transition
            environmental_entities = self._get_area_environmental_entities(area_id)
            is_environmental = entity_id in environmental_entities

            if is_environmental:
                # Check for environmental state transition
                current_env_state = self._get_current_environmental_state(area_id)
                transition = self._detect_environmental_transition(
                    area_id, current_env_state
                )

                # Update cache for next comparison
                self._previous_env_state[area_id] = current_env_state

                # Before the transition check: a dark reading after a brightness
                # turn-off suspends the area, and its became_dark transition below
                # turns the lights back on
                suspended = self._is_illuminance_reading(
                    area_id, event
                ) and self._judge_bright_off_by_reading(
                    area_id, bool(current_env_state.get("is_dark"))
                )

                if transition:
                    _LOGGER.debug(
                        f"Environmental transition detected for {area_id}: {transition} "
                        f"(triggered by {entity_id})"
                    )
                    # Environmental transition detected, trigger immediate evaluation
                    # Use separate debounce key for environmental triggers
                    key = f"{area_id}_env_transition"
                else:
                    # Environmental entity changed but no transition, skip. A
                    # self-correction set by this reading has no evaluation to run
                    # it (the area was already dark, through the sun): it must not
                    # wait for a later one
                    if suspended:
                        self._self_correction_due.discard(area_id)
                    _LOGGER.debug(
                        f"Environmental entity {entity_id} changed for {area_id} "
                        f"but no transition detected, skipping"
                    )
                    continue
            else:
                # Non-environmental entity (presence or condition entity)
                key = f"{area_id}_{entity_id}"

            if key in self._debounce_tasks and not self._debounce_tasks[key].done():
                _LOGGER.debug(
                    f"[DEBOUNCE] {key}: Cancelled previous rule evaluation task, rescheduling"
                )
                self._debounce_tasks[key].cancel()

            _LOGGER.debug(
                f"[DEBOUNCE] {key}: Scheduled rule evaluation with {DEBOUNCE_SECONDS}s delay"
            )
            self._debounce_tasks[key] = asyncio.create_task(
                self._async_evaluate_rule_debounced(
                    area_id, entity_id, is_environmental=is_environmental
                )
            )

    async def _async_evaluate_rule_debounced(
        self,
        area_id: str,
        entity_id: str,
        is_environmental: bool = False,
    ) -> None:
        """
        Evaluate rule after debounce delay.

        Args:
            area_id: Area ID
            entity_id: Entity that changed
            is_environmental: True if triggered by environmental transition
        """
        await asyncio.sleep(DEBOUNCE_SECONDS)

        trigger_type = "environmental transition" if is_environmental else entity_id
        _LOGGER.debug(f"Evaluating rule for {area_id} (triggered by {trigger_type})")

        await self._async_evaluate_and_execute(
            area_id, is_environmental=is_environmental
        )

    async def _async_evaluate_and_execute(
        self, area_id: str, is_environmental: bool = False
    ) -> None:
        """
        Evaluate conditions and execute actions based on current activity.

        Uses dynamic app-based architecture:
        1. Get current activity from ActivityTracker
        2. Get app assignment for area from AppStorage
        3. Get activity_actions for current activity from app
        4. Evaluate conditions (if any)
        5. Execute actions if conditions match

        Args:
            area_id: Area ID
            is_environmental: True if triggered by environmental transition
        """
        self._stats["total_triggers"] += 1

        # The self-correction turns the lights back on whatever the cooldown: once
        # suspended the area stays dark until it is empty, so a blocked turn-on
        # would leave it dark with the lights off. It belongs to the next
        # evaluation of the area dark, the one that turns the lights back on, and
        # is used up here even when that evaluation is skipped (switch off, no
        # actions for the activity...): a later dark transition (a reading above
        # the threshold for a moment, then dark again) obeys the cooldown. Only a
        # turn-on that fails or is cancelled keeps it due (below)
        self_correction = (
            is_environmental
            and area_id in self._self_correction_due
            and self.area_manager is not None
            and bool(
                self.area_manager.get_area_environmental_state(area_id).get("is_dark")
            )
        )
        if self_correction:
            self._self_correction_due.discard(area_id)

        if area_id not in self._assignments:
            _LOGGER.debug(f"No assignment for area {area_id}")
            return

        if not self.activity_tracker:
            _LOGGER.warning(
                f"Assignment exists for {area_id} but no activity tracker available"
            )
            return

        # For environmental transitions, preserve current activity state
        # For activity transitions (presence sensors), recalculate from sensors
        if is_environmental:
            current_activity = self.activity_tracker.get_activity(area_id)
        else:
            current_activity = await self.activity_tracker.async_evaluate_activity(
                area_id
            )

        if current_activity == ACTIVITY_EMPTY:
            # An empty area lets brightness turn the lights off again, and forgets a
            # brightness turn-off still waiting for a reading that judges it
            self._bright_off_pending.pop(area_id, None)
            self._self_correction_due.discard(area_id)
            if self.area_manager:
                self.area_manager.release_bright_off_suspension(area_id)
                self.area_manager.release_manual_off_suspension(area_id)

        if current_activity == ACTIVITY_EMPTY or self._is_transition_state(
            current_activity
        ):
            # The presence is over or fading: the next activity enters anew
            self._enter_runs.pop(area_id, None)

        if current_activity != ACTIVITY_EMPTY and self._manual_off_suspended(area_id):
            # A light turned off by hand: no turn-on, dimming nor brightness
            # turn-off until the area is empty, whose action still runs (#49)
            _LOGGER.debug(
                f"Rule {area_id}:{current_activity} skipped: suspended by a manual "
                f"turn-off until the area is empty"
            )
            return

        assignment = self._assignments[area_id]
        app_id = assignment.get("app_id")

        if not app_id:
            _LOGGER.warning(f"No app_id in assignment for area {area_id}")
            return

        app = self.app_storage.get_app(app_id)
        if not app:
            _LOGGER.warning(f"App {app_id} not found for area {area_id}")
            return

        if not self._feature_switch_on(area_id, app_id):
            return

        activity_actions = app.get("activity_actions", {})
        if current_activity not in activity_actions:
            _LOGGER.debug(
                f"No actions defined for activity '{current_activity}' in app {app_id}"
            )
            return

        action_config = activity_actions[current_activity]
        conditions = action_config.get("conditions", [])
        actions = action_config.get("actions", [])
        logic = action_config.get("logic", "and")

        from ..const import DOMAIN

        entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry_id, {})
        coordinator = entry_data.get("coordinator")
        previous_activity = (
            coordinator.previous_activities.get(area_id) if coordinator else None
        )

        try:
            conditions_met = await self.condition_evaluator.evaluate_conditions(
                conditions, area_id, logic
            )

            if conditions_met:
                if is_environmental:
                    # The area is dark again: a pending brightness turn-off no longer
                    # applies, even when the enter actions below are skipped (cooldown,
                    # transition already run); left armed, it would turn the lights
                    # off in the dark
                    self._cancel_exit_action_timeout(area_id)

                # Check cooldown for "enter" actions
                # For environmental triggers, use configurable environmental_check_interval
                # For activity triggers, use fixed COOLDOWN_SECONDS
                # A transition state acts once per entry: a relative action (dim by 10%)
                # would otherwise add up on every re-evaluation until the next state
                transition_entry = (
                    self.activity_tracker.get_activity_start(area_id)
                    if self._is_transition_state(current_activity)
                    else None
                )
                if (
                    transition_entry is not None
                    and self._transition_runs.get(area_id) == transition_entry
                ):
                    _LOGGER.debug(
                        f"Rule {area_id}:{current_activity} already ran for this entry, skipping"
                    )
                    return

                # Any other activity also acts once per entry (issue #43): a
                # reading, a motion or a condition that changes nothing would
                # override a manual dim. Only an environmental transition (dark
                # again, the self-correction of #4) runs them again
                entry = (
                    self.activity_tracker.get_activity_start(area_id)
                    if transition_entry is None
                    else None
                )
                previous_run = self._enter_runs.get(area_id)
                if (
                    not is_environmental
                    and entry is not None
                    and previous_run is not None
                    and (previous_run[0] == entry or previous_run[1] == actions)
                ):
                    _LOGGER.debug(
                        f"Rule {area_id}:{current_activity} already ran for this "
                        f"presence, skipping"
                    )
                    return

                # SPECIAL CASE: Bypass cooldown when leaving a transition state (inactive)
                # This ensures lights turn on when movement is re-detected after inactivity
                bypass_cooldown = (
                    previous_activity != current_activity
                    and self._is_transition_state(previous_activity)
                )

                if is_environmental:
                    if (
                        not bypass_cooldown
                        and not self_correction
                        and not self._check_environmental_cooldown(area_id, "enter")
                    ):
                        self._stats["cooldown_blocks"] += 1
                        _LOGGER.debug(
                            f"Rule {area_id}:{current_activity} (environmental) enter actions in cooldown, skipping"
                        )
                        return
                else:
                    if not bypass_cooldown and not self._check_cooldown(
                        area_id, current_activity
                    ):
                        self._stats["cooldown_blocks"] += 1
                        _LOGGER.debug(
                            f"Rule {area_id}:{current_activity} (activity) enter actions in cooldown, skipping"
                        )
                        return

                if bypass_cooldown:
                    _LOGGER.info(
                        f"Rule {area_id}: Bypassing cooldown for {previous_activity} → {current_activity} transition (from transition state)"
                    )

                _LOGGER.info(
                    f"Conditions met for {area_id} (activity: {current_activity}), executing actions"
                )

                # Claimed before the await: an evaluation can start during the service call
                if transition_entry is not None:
                    self._transition_runs[area_id] = transition_entry
                if entry is not None:
                    self._enter_runs[area_id] = (entry, actions)

                # The lights turn on at the area's brightness, whatever the app's
                # (issue public#5). The lights already on keep theirs, except
                # on the entry back from a transition state, whose dim is Linus
                # Brain's own, not a level chosen by hand. previous_activity stays
                # until the next activity change: a dark transition later in the
                # same presence leaves the lights on as they are. Automatic
                # lighting only: another app keeps its actions as written
                is_autolight = app_id == "automatic_lighting"
                turn_on_brightness = None
                if is_autolight:
                    turn_on_brightness = (
                        self.area_manager.get_turn_on_brightness(area_id)
                        if self.area_manager is not None
                        else DEFAULT_TURN_ON_BRIGHTNESS_PCT
                    )

                success = False
                try:
                    success = await self.action_executor.execute_actions(
                        actions,
                        area_id,
                        current_activity=current_activity,
                        previous_activity=previous_activity,
                        turn_on_brightness_pct=turn_on_brightness,
                        relight_lit_lights=(
                            is_autolight
                            and not is_environmental
                            and self._is_transition_state(previous_activity)
                        ),
                    )
                finally:
                    # A self-correction that failed or was cancelled is still due
                    if self_correction and not success:
                        self._self_correction_due.add(area_id)
                    # An entry whose actions failed or were cancelled did not run:
                    # back to the run it replaced, if any
                    if (
                        not success
                        and entry is not None
                        and self._enter_runs.get(area_id) == (entry, actions)
                    ):
                        if previous_run is not None:
                            self._enter_runs[area_id] = previous_run
                        else:
                            del self._enter_runs[area_id]

                if success:
                    self._stats["successful_executions"] += 1
                    # Lights turned on by any evaluation: the self-correction is done
                    self._self_correction_due.discard(area_id)

                    # Update cooldown tracking based on trigger type
                    if is_environmental:
                        # For environmental triggers, update environmental cooldown
                        self._update_environmental_cooldown(area_id, "enter")
                    else:
                        # For activity triggers, update last_triggered
                        self._update_last_triggered(area_id, current_activity)

                    self._last_actions[area_id] = {
                        "activity": current_activity,
                        "timestamp": dt_util.utcnow().isoformat(),
                        "actions": actions,
                    }
                    self._update_switch_last_action(area_id)

                    if coordinator:
                        rule_info = {
                            "rule_name": f"{app_id}:{current_activity}",
                            "timestamp": dt_util.utcnow().isoformat(),
                            "conditions_met": True,
                            "actions_count": len(actions),
                            "activity": current_activity,
                            "app_id": app_id,
                        }
                        coordinator.last_rules[area_id] = rule_info
                        _LOGGER.debug(f"Updated last_rule tracking for {area_id}")
                else:
                    self._stats["failed_executions"] += 1
                    # Failed: the next evaluation of this entry may try again
                    if (
                        transition_entry is not None
                        and self._transition_runs.get(area_id) == transition_entry
                    ):
                        del self._transition_runs[area_id]

            else:
                _LOGGER.debug(
                    f"Conditions not met for {area_id} (activity: {current_activity})"
                )

                # Check if we should schedule exit actions with timeout
                # Exit actions run when:
                # 1. Environmental transition occurred (e.g., became_bright)
                # 2. Conditions are no longer met
                # 3. on_exit actions are defined
                if is_environmental:
                    on_exit = action_config.get("on_exit", [])
                    if on_exit:
                        if (
                            self.area_manager
                            and self._has_lux_condition(conditions)
                            and self.area_manager.get_area_illuminance(area_id) is None
                        ):
                            # No illuminance sensor: the sun alone never turns the
                            # lights off, only an empty area does
                            _LOGGER.debug(
                                f"Rule {area_id}:{current_activity}: no illuminance sensor, "
                                f"the sun does not turn the lights off"
                            )
                            return

                        # The delay is the app's (not the activity's timeout, which
                        # can be 1 s; issue #50: from the cloud, at least 60 s) and no
                        # exit cooldown applies: the delay, the dead band and the
                        # self-correction keep the lights from flapping
                        exit_delay = lighting_settings.exit_delay_seconds(
                            app, ENVIRONMENTAL_EXIT_DELAY_SECONDS
                        )
                        _LOGGER.info(
                            f"Environmental transition with conditions not met for {area_id} "
                            f"(activity: {current_activity}), scheduling exit actions with "
                            f"{exit_delay:g}s delay"
                        )
                        self._schedule_exit_action_timeout(
                            area_id,
                            on_exit,
                            exit_delay,
                            current_activity,
                            previous_activity,
                        )

        except Exception as err:
            _LOGGER.error(
                f"Error evaluating app {app_id} for {area_id}:{current_activity}: {err}"
            )
            self._stats["failed_executions"] += 1

    def _feature_switch_on(self, area_id: str, app_id: str) -> bool:
        """Tell whether the area's switch for this app is on (a missing one is off)."""
        switch_entity_id = f"switch.linus_brain_feature_{app_id}_{area_id}"
        switch_state = self.hass.states.get(switch_entity_id)

        if switch_state is None:
            _LOGGER.debug(
                f"Switch {switch_entity_id} not found, assuming app {app_id} is disabled for area {area_id}"
            )
            return False

        if switch_state.state != "on":
            _LOGGER.debug(
                f"App {app_id} not enabled for area {area_id} (switch is {switch_state.state}), skipping execution"
            )
            return False

        return True

    def _is_transition_state(self, activity_id: str | None) -> bool:
        """Tell whether an activity is a transition state (e.g. inactive)."""
        if not activity_id or not self.activity_tracker:
            return False
        activity = self.activity_tracker._activities.get(activity_id, {})
        return activity.get("is_transition_state", False) is True

    def _check_cooldown(self, area_id: str, activity_type: str | None = None) -> bool:
        """
        Check if an activity-based rule is in cooldown period.

        Only activity triggers go through this method: they share a fixed COOLDOWN_SECONDS
        window keyed on area/activity in `_last_triggered`.

        Environmental triggers do NOT use this method. Their cooldown is tracked in
        `_last_environmental_action` by `_check_environmental_cooldown()` /
        `_update_environmental_cooldown()`, which use a configurable interval for the
        turn-on; the exit timestamp is only a record.

        Args:
            area_id: Area ID
            activity_type: Optional activity type for activity-based rules

        Returns:
            True if not in cooldown, False if in cooldown
        """
        cooldown_key = f"{area_id}_{activity_type}" if activity_type else area_id

        if cooldown_key not in self._last_triggered:
            return True

        last_trigger = self._last_triggered[cooldown_key]

        # Activity-based triggers use fixed cooldown
        cooldown_until = last_trigger + timedelta(seconds=COOLDOWN_SECONDS)

        return dt_util.utcnow() > cooldown_until

    def _check_environmental_cooldown(
        self, area_id: str, action_type: str = "enter"
    ) -> bool:
        """
        Check if environmental-based action is in cooldown period.

        The enter cooldown is the minimum delay between two turn-ons for darkness:
        environmental_check_interval from app_storage (default 30 s). Only "enter"
        is checked: the brightness turn-off has its own delay (the app's), the dead band
        and the self-correction, and its "exit" timestamp is only a record (issue
        #4); the self-correction uses _bright_off_pending, not this timestamp.

        Args:
            area_id: Area ID
            action_type: Type of action - "enter" for lights ON, "exit" for lights OFF

        Returns:
            True if not in cooldown, False if in cooldown
        """
        if area_id not in self._last_environmental_action:
            return True

        if action_type not in self._last_environmental_action[area_id]:
            return True

        # Get cooldown value from app_storage (default 30 seconds)
        cooldown_seconds = DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL
        if self.app_storage and hasattr(self.app_storage, "_data"):
            try:
                stored_cooldown = self.app_storage._data.get(
                    "environmental_check_interval"
                )
                if stored_cooldown is not None and isinstance(
                    stored_cooldown, (int, float)
                ):
                    cooldown_seconds = int(stored_cooldown)
            except Exception:  # noqa: S110 - silence délibérée, cf. commentaire
                # Fall back to default if retrieval fails
                pass

        last_environmental_action = self._last_environmental_action[area_id][
            action_type
        ]
        cooldown_until = last_environmental_action + timedelta(seconds=cooldown_seconds)

        return dt_util.utcnow() > cooldown_until

    def _update_environmental_cooldown(
        self, area_id: str, action_type: str = "enter"
    ) -> None:
        """
        Update last environmental-based action timestamp for an area.

        Args:
            area_id: Area ID
            action_type: Type of action - "enter" for lights ON, "exit" for lights OFF
        """
        if area_id not in self._last_environmental_action:
            self._last_environmental_action[area_id] = {}

        self._last_environmental_action[area_id][action_type] = dt_util.utcnow()

    def _cancel_exit_action_timeout(self, area_id: str) -> None:
        """
        Cancel any pending exit action timeout for an area.

        Args:
            area_id: The area ID
        """
        if area_id in self._exit_timeout_tasks:
            task = self._exit_timeout_tasks[area_id]
            if not task.done():
                task.cancel()
                _LOGGER.info(
                    f"[EXIT_TIMEOUT] {area_id}: Cancelled pending exit action timeout"
                )
            del self._exit_timeout_tasks[area_id]

        # Clean up metadata as well
        if area_id in self._exit_timeout_metadata:
            del self._exit_timeout_metadata[area_id]

    def _schedule_exit_action_timeout(
        self,
        area_id: str,
        on_exit_actions: list,
        timeout_seconds: float,
        current_activity: str,
        previous_activity: str | None = None,
    ) -> None:
        """
        Schedule exit actions to execute after a timeout period.

        This allows environmental transitions (e.g., dark→bright) to delay
        turning off lights, similar to activity timeouts.

        Args:
            area_id: The area ID
            on_exit_actions: List of exit actions to execute
            timeout_seconds: Timeout duration in seconds
            current_activity: Current activity state
            previous_activity: Previous activity state
        """
        # Cancel any existing exit timeout first
        self._cancel_exit_action_timeout(area_id)

        # Store metadata for calculating remaining time
        self._exit_timeout_metadata[area_id] = {
            "start_time": dt_util.utcnow(),
            "duration": timeout_seconds,
        }

        task = asyncio.create_task(
            self._exit_action_timeout_handler(
                area_id,
                on_exit_actions,
                timeout_seconds,
                current_activity,
                previous_activity,
            )
        )
        self._exit_timeout_tasks[area_id] = task
        _LOGGER.info(
            f"[EXIT_TIMEOUT] {area_id}: Scheduled {timeout_seconds}s timeout for exit actions"
        )

    async def _exit_action_timeout_handler(
        self,
        area_id: str,
        on_exit_actions: list,
        timeout_seconds: float,
        current_activity: str,
        previous_activity: str | None = None,
    ) -> None:
        """
        Handle the execution of exit actions after timeout expires.

        Args:
            area_id: The area ID
            on_exit_actions: List of exit actions to execute
            timeout_seconds: Timeout duration in seconds
            current_activity: Current activity state
            previous_activity: Previous activity state
        """
        try:
            _LOGGER.debug(
                f"[EXIT_TIMEOUT] {area_id}: Waiting {timeout_seconds}s before executing exit actions"
            )
            await asyncio.sleep(timeout_seconds)

            verdict = self._exit_verdict(area_id)
            while verdict == "rearm":
                # Back inside the band, or no reading: the area is still bright,
                # so no new became_bright will come to schedule an exit; dropping
                # this one would lose it (issue #4, cause 4). Wait one more delay;
                # at an expiry it turns off on "run", and is dropped on the other
                # verdicts of _exit_verdict (switch off, area empty, no exit in the
                # activity, lights already off, dark again); it also ends on the
                # usual cancellations (dark reading, disable, shutdown). Turning
                # the switch off does not cancel it by itself
                _LOGGER.info(
                    f"[EXIT_TIMEOUT] {area_id}: No reading above the bright limit, "
                    f"waiting {timeout_seconds}s more"
                )
                self._exit_timeout_metadata[area_id] = {
                    "start_time": dt_util.utcnow(),
                    "duration": timeout_seconds,
                }
                await asyncio.sleep(timeout_seconds)
                verdict = self._exit_verdict(area_id)

            if verdict != "run":
                _LOGGER.info(
                    f"[EXIT_TIMEOUT] {area_id}: Timeout expired, exit actions dropped "
                    f"({verdict})"
                )
                return

            _LOGGER.info(
                f"[EXIT_TIMEOUT] {area_id}: Timeout expired, executing exit actions"
            )

            success = await self._turn_off_for_brightness(
                area_id, on_exit_actions, current_activity, previous_activity
            )

            if success:
                self._stats["successful_executions"] += 1
                # A record of the last brightness turn-off: no cooldown reads it
                # since issue #4, the self-correction uses _bright_off_pending
                self._update_environmental_cooldown(area_id, "exit")

                self._last_actions[area_id] = {
                    "activity": current_activity,
                    "timestamp": dt_util.utcnow().isoformat(),
                    "actions": on_exit_actions,
                    "action_type": "on_exit",
                }
                self._update_switch_last_action(area_id)

        except asyncio.CancelledError:
            _LOGGER.debug(
                f"[EXIT_TIMEOUT] {area_id}: Exit action timeout was cancelled"
            )
            raise
        except Exception as err:
            _LOGGER.error(
                f"[EXIT_TIMEOUT] {area_id}: Error executing exit actions: {err}"
            )
            self._stats["failed_executions"] += 1
        finally:
            # Only this task's own tracking: a newer exit may have replaced it
            if self._exit_timeout_tasks.get(area_id) is asyncio.current_task():
                del self._exit_timeout_tasks[area_id]
                self._exit_timeout_metadata.pop(area_id, None)

    def _exit_verdict(self, area_id: str) -> str:
        """
        Tell what a brightness exit does once its delay is over.

        "run" turns the lights off, "rearm" waits one more delay; any other value
        names why it is dropped. Five minutes is long enough for things to change,
        so the exit checks again before acting (issue #4: the lights turn off once
        the reading stays above the bright value for the delay):

        - the area's switch turned off: the lights are left alone, as it promises;
        - the area empty: its own action turns the lights off;
        - the activity now has no exit in the app (a custom app; the default
          one has an exit in movement, occupied and inactive, issue #46): a
          turn-off there would leave the room dark, since no turn-on for
          darkness exists in that activity to correct it;
        - a light turned off by hand suspends the area (#49): a light turned
          back on by hand during the suspension stays on;
        - every light of the area already off (turned off by hand): nothing to
          turn off, and a turn-off marked for a reading that judges it would
          let a later dark reading suspend the area wrongly;
        - the area dark again (a dark reading whose evaluation has not run yet,
          or a suspension): no turn-off;
        - with an illuminance sensor, a reading back at or under the bright limit
          (a spike that fell back inside the band): "rearm";
        - a rule on darkness and no reading (sensor unavailable): "rearm", the
          sun alone does not turn the lights off, as in an area without sensor.
        """
        app_id = self._assignments.get(area_id, {}).get("app_id")
        if not app_id or not self._feature_switch_on(area_id, app_id):
            return "lighting switched off"
        activity = (
            self.activity_tracker.get_activity(area_id)
            if self.activity_tracker
            else None
        )
        if activity == ACTIVITY_EMPTY:
            return "area empty"
        action_config = self._activity_actions(app_id, activity)
        if not action_config or not action_config.get("on_exit"):
            return f"no exit in {activity}"
        if not self.area_manager:
            return "run"
        if self._manual_off_suspended(area_id):
            # A light turned back on by hand during the suspension stays on (#49)
            return "manual turn-off"
        if not self.area_manager.area_light_is_on(area_id):
            return "lights already off"

        env_state = self.area_manager.get_area_environmental_state(area_id)
        if env_state.get("is_dark"):
            return "dark again"
        if self.area_manager.get_area_illuminance(area_id) is None:
            conditions = action_config.get("conditions", [])
            return "rearm" if self._has_lux_condition(conditions) else "run"
        illuminance = env_state.get("illuminance")
        bright_threshold = env_state.get("bright_threshold")
        if (
            isinstance(illuminance, (int, float))
            and isinstance(bright_threshold, (int, float))
            and illuminance <= bright_threshold
        ):
            return "rearm"
        return "run"

    def _activity_actions(
        self, app_id: str, activity: str | None
    ) -> dict[str, Any] | None:
        """The app's configuration for an activity, None when it defines none."""
        app = self.app_storage.get_app(app_id) if activity else None
        if not app:
            return None
        config: dict[str, Any] | None = app.get("activity_actions", {}).get(activity)
        return config

    async def _turn_off_for_brightness(
        self,
        area_id: str,
        on_exit_actions: list,
        current_activity: str,
        previous_activity: str | None,
    ) -> bool:
        """Run a brightness turn-off, marked for a reading that judges it (#4).

        The marker is set before the call: a dark reading that comes while a slow
        call still runs is the lamps going off. It stays when the call fails,
        raises or is cancelled, since one bulb that fails makes the whole call
        fail while the others went off. Unlike a marker that blocks a retry (a
        failed action must lift it, learning-log #44), this one blocks nothing: it
        only lets a later reading judge the turn-off.
        """
        self._bright_off_pending[area_id] = None
        try:
            result: bool = await self.action_executor.execute_actions(
                on_exit_actions,
                area_id,
                current_activity=current_activity,
                previous_activity=previous_activity,
            )
            return result
        finally:
            # Unless a reading during the call already judged it, or the area
            # emptied meanwhile: a bright reading counts once the lamps settled
            if area_id in self._bright_off_pending:
                self._bright_off_pending[area_id] = dt_util.utcnow() + timedelta(
                    seconds=BRIGHT_OFF_SETTLE_SECONDS
                )

    def get_exit_timeout_remaining(self, area_id: str) -> float | None:
        """
        Get time remaining before exit actions execute.

        Args:
            area_id: The area ID

        Returns:
            Seconds remaining before exit timeout expires, or None if no timeout active
        """
        if area_id not in self._exit_timeout_metadata:
            return None

        metadata = self._exit_timeout_metadata[area_id]
        start_time = metadata["start_time"]
        duration = metadata["duration"]

        elapsed = (dt_util.utcnow() - start_time).total_seconds()
        remaining = duration - elapsed

        return max(0, remaining) if remaining > 0 else None

    def _update_last_triggered(
        self, area_id: str, activity_type: str | None = None
    ) -> None:
        """
        Update last triggered timestamp for an activity-based area/activity rule.

        Environmental triggers do NOT use this method. Their timestamps live in
        `_last_environmental_action` and are written by `_update_environmental_cooldown()`.

        Args:
            area_id: Area ID
            activity_type: Optional activity type for activity-based rules
        """
        cooldown_key = f"{area_id}_{activity_type}" if activity_type else area_id
        self._last_triggered[cooldown_key] = dt_util.utcnow()

    async def reload_assignments(self) -> int:
        """
        Reload all assignments from storage.

        Returns:
            Number of assignments reloaded
        """
        _LOGGER.info("Reloading assignments from storage")

        for area_id in list(self._assignments.keys()):
            await self.disable_area(area_id)

        self._assignments = self.app_storage.get_assignments()

        for area_id, assignment in self._assignments.items():
            if assignment.get("enabled", True):
                await self.enable_area(area_id)

        _LOGGER.info(f"Reloaded {len(self._assignments)} assignments")
        return len(self._assignments)

    def get_stats(self) -> dict[str, Any]:
        """
        Get rule engine statistics.

        Returns:
            Dictionary with statistics
        """
        return {
            "total_assignments": len(self._assignments),
            **self._stats,
        }

    async def get_assignment(self, area_id: str) -> dict[str, Any] | None:
        """
        Get assignment for an area.

        Args:
            area_id: Area ID

        Returns:
            Assignment data or None
        """
        return self._assignments.get(area_id)

    async def delete_assignment(self, area_id: str) -> bool:
        """
        Delete assignment for an area.

        Args:
            area_id: Area ID

        Returns:
            True if deleted successfully
        """
        await self.disable_area(area_id)

        if area_id in self._assignments:
            del self._assignments[area_id]

        self.app_storage.remove_assignment(area_id)
        return await self.app_storage.async_save()

    def _update_switch_attributes(
        self, area_id: str, assignment_data: dict[str, Any]
    ) -> None:
        """
        Update switch entity attributes with assignment data.

        Args:
            area_id: Area ID
            assignment_data: Assignment metadata to display in switch attributes
        """
        from ..const import DOMAIN

        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry_id, {})
            switches = entry_data.get("switches", {})
            switch = switches.get(area_id)
            if switch and hasattr(switch, "update_rule_data"):
                switch.update_rule_data(assignment_data)
                _LOGGER.debug(f"Updated switch attributes for {area_id}")
        except Exception as err:
            _LOGGER.debug(f"Could not update switch attributes for {area_id}: {err}")

    def _update_switch_last_action(self, area_id: str) -> None:
        """
        Update switch entity with last action info.

        Args:
            area_id: Area ID
        """
        from ..const import DOMAIN

        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry_id, {})
            switches = entry_data.get("switches", {})
            switch = switches.get(area_id)
            if switch and hasattr(switch, "update_last_action"):
                last_action = self._last_actions.get(area_id)
                if last_action:
                    switch.update_last_action(last_action)
                    _LOGGER.debug(f"Updated last action for {area_id}")
        except Exception as err:
            _LOGGER.debug(f"Could not update switch last action for {area_id}: {err}")
