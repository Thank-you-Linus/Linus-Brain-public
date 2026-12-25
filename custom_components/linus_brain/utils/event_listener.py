"""
Event Listener for Linus Brain

This module listens to Home Assistant state changes for relevant entities
and triggers immediate updates to Supabase when changes occur.

Key responsibilities:
- Register state change listeners for monitored entities
- Filter events by domain and device class
- Trigger coordinator updates for affected areas
- Hand light changes of an area to the rule engine (manual turn-off, #49), to
  the lux jump meter (TK-956) and to the cloud capture; illuminance readings
  to the lux jump meter too
- Hand a user's adjustment of a light already on (brightness, color
  temperature, color, TK-991) to the cloud capture only, never to the rule
  engine, the lux jump meter nor the area activity
- Record Linus Brain's own light changes of an area (turn-on, turn-off,
  brightness change, recognized by their Context) in the coordinator's
  BrainActionLog, so the cloud capture marks the manual actions that correct
  them (TK-992)
- Handle listener lifecycle (start/stop)
"""

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import (
    Context,
    Event,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)

from .brain_corrections import BRAIN_BRIGHTNESS, BRAIN_TURN_OFF, BRAIN_TURN_ON
from .state_validator import is_state_valid
from .timeout_manager import TimeoutManager

if TYPE_CHECKING:
    from ..coordinator import LinusBrainCoordinator
    from .light_jump import LightJumpMeter
    from .light_learning import LightLearning

# Type alias for JSON-like dictionaries (stats, debug info, etc.)
JsonDict = dict[str, Any]

_LOGGER = logging.getLogger(__name__)

# Device classes to monitor (for binary_sensor and sensor)
MONITORED_DEVICE_CLASSES = ["motion", "presence", "occupancy", "illuminance"]


class EventListener:
    """
    Listens to entity state changes and triggers updates.

    This class:
    - Monitors state changes for relevant entities
    - Determines which area is affected
    - Triggers immediate data sync for that area
    - Prevents unnecessary updates (debouncing)
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: "LinusBrainCoordinator",
        light_learning: "LightLearning | None" = None,
    ) -> None:
        """
        Initialize the event listener.

        Args:
            hass: Home Assistant instance
            coordinator: LinusBrainCoordinator instance
            light_learning: Optional LightLearning instance for capturing manual light actions
        """
        self.hass = hass
        self.coordinator = coordinator
        self.light_learning = light_learning
        # Lux jump of Linus Brain's own turn-ons (TK-956), set by the setup
        # only with the trust contract accepted
        self.light_jump_meter: LightJumpMeter | None = None
        self._listeners: list[Callable[[], None]] = []
        self._last_update_times: dict[str, float] = {}

        # Use TimeoutManager for debouncing area updates
        self._debounce_manager = TimeoutManager(
            logger=_LOGGER, logger_prefix="[DEBOUNCE]"
        )

        self._debounce_interval = 5.0

    def _should_process_entity(self, entity_id: str, state: State) -> bool:
        """
        Determine if an entity should be processed based on domain and device class.

        Args:
            entity_id: The entity ID
            state: The entity's state object

        Returns:
            True if entity should be processed, False otherwise
        """
        from homeassistant.helpers import entity_registry as er

        from .area_manager import get_monitored_domains

        domain = split_entity_id(entity_id)[0]

        # IMPORTANT: Ignore Linus Brain's own entities to prevent feedback loops
        # Our sensors (context, insights, stats, etc.) should not trigger area updates
        if entity_id.startswith(("sensor.linus_brain_", "switch.linus_brain_")):
            return False

        # Get dynamic monitored domains (includes base + activity detection_conditions)
        monitored_domains = get_monitored_domains()

        # Check if domain is monitored
        if domain not in monitored_domains:
            return False

        # For media_player, always process (lights never get here: they are
        # routed before this filter, see _route_light_change)
        if domain == "media_player":
            return True

        # Try to get device_class from state attributes first, then from entity_registry
        device_class = state.attributes.get(
            "original_device_class"
        ) or state.attributes.get("device_class")

        # If no device_class in state, check entity_registry (for entities with original_device_class set)
        if not device_class:
            ent_reg = er.async_get(self.hass)
            entity_entry = ent_reg.async_get(entity_id)
            if entity_entry:
                device_class = (
                    entity_entry.original_device_class or entity_entry.device_class
                )

        return device_class in MONITORED_DEVICE_CLASSES

    def _is_illuminance(self, entity_id: str, state: State) -> bool:
        """Tell whether a sensor gives illuminance (state, then registry)."""
        if split_entity_id(entity_id)[0] != "sensor":
            return False
        device_class = state.attributes.get(
            "original_device_class"
        ) or state.attributes.get("device_class")
        if not device_class:
            from homeassistant.helpers import entity_registry as er

            entry = er.async_get(self.hass).async_get(entity_id)
            if entry:
                device_class = entry.original_device_class or entry.device_class
        return device_class == "illuminance"

    async def _deferred_area_update(self, area: str) -> None:
        """
        Execute a deferred update for an area.

        Args:
            area: The area ID
        """
        _LOGGER.debug(f"Executing deferred update for area {area}")
        await self.coordinator.async_send_area_update(area)

    def _should_debounce(self, area: str, entity_id: str, new_state: State) -> bool:
        """
        Check if an update for an area should be debounced.

        If debouncing is needed, schedules a deferred update that will be automatically
        cancelled and rescheduled if more events arrive.

        Special handling: Motion/presence sensors turning OFF are never debounced,
        as this is a critical event that triggers activity transitions.

        Args:
            area: The area ID
            entity_id: The entity that changed
            new_state: The new state of the entity

        Returns:
            True if update should be deferred (debounced), False if should process now
        """
        import time

        # Skip invalid states
        if not is_state_valid(new_state):
            _LOGGER.debug(
                f"Skipping debounce check for {entity_id} with invalid state: {new_state.state}"
            )
            return True  # Debounce (skip) invalid states

        domain = split_entity_id(entity_id)[0]
        device_class = new_state.attributes.get(
            "original_device_class"
        ) or new_state.attributes.get("device_class")

        if domain == "binary_sensor" and device_class in (
            "motion",
            "presence",
            "occupancy",
        ):
            if new_state.state == "off":
                _LOGGER.debug(f"Sensor {entity_id} OFF, bypassing debounce")
                self._last_update_times[area] = time.time()
                self._debounce_manager.cancel(area)
                return False

            if new_state.state == "on":
                current_activity = self.coordinator.get_area_activity(area)
                if current_activity == "inactive":
                    _LOGGER.debug(
                        f"Sensor {entity_id} ON while inactive, bypassing debounce"
                    )
                    self._last_update_times[area] = time.time()
                    self._debounce_manager.cancel(area)
                    return False

        current_time = time.time()
        last_update = self._last_update_times.get(area, 0)

        if current_time - last_update < self._debounce_interval:
            # Schedule deferred update using TimeoutManager
            # This automatically cancels and replaces any existing pending update
            _LOGGER.debug(f"Scheduling deferred update for area {area}")
            self._debounce_manager.schedule(
                key=area,
                delay=self._debounce_interval,
                callback=self._deferred_area_update,
                area=area,
            )
            return True

        self._last_update_times[area] = current_time
        return False

    @callback
    def _async_state_changed_listener(self, event: Event[Any]) -> None:
        """
        Handle state change events.

        This callback is invoked whenever a monitored entity changes state.
        It determines the affected area and triggers an update.

        Args:
            event: The state change event
        """
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")

        if not new_state or not entity_id:
            return

        # Ignore transitions FROM invalid states (startup restoration)
        # This prevents triggering rules when HA restores states from storage
        if old_state and not is_state_valid(old_state):
            _LOGGER.debug(
                f"Ignoring {entity_id}: transition from invalid state "
                f"({old_state.state} -> {new_state.state})"
            )
            return

        domain = split_entity_id(entity_id)[0]

        # Lights are routed before _should_process_entity: 'light' is not a
        # monitored domain (it would make light changes re-evaluate areas), so
        # the filter below would drop every light change (#48).
        if domain == "light":
            self._route_light_change(entity_id, new_state, old_state, event.context)
            return

        if not self._should_process_entity(entity_id, new_state):
            return

        if old_state and old_state.state == new_state.state:
            return

        _LOGGER.debug(
            f"State changed for {entity_id}: {old_state.state if old_state else 'unknown'} -> {new_state.state}"
        )

        area = self.coordinator.area_manager.get_entity_area(entity_id)

        if not area:
            # Get device class for logging
            device_class = new_state.attributes.get(
                "device_class"
            ) or new_state.attributes.get("original_device_class")

            _LOGGER.debug(
                f"Entity {entity_id} (device_class={device_class}) has no associated area, skipping"
            )
            return

        # Every illuminance reading reaches the lux jump meter, before the
        # debounce (which would drop the readings that measure the jump)
        if self.light_jump_meter is not None and self._is_illuminance(
            entity_id, new_state
        ):
            self.light_jump_meter.illuminance_changed(area)

        if self._should_debounce(area, entity_id, new_state):
            _LOGGER.debug(f"Debouncing update for area {area} from {entity_id}")
            return

        _LOGGER.debug(
            f"Triggering update for area {area} from {entity_id} (state={new_state.state})"
        )

        task = self.hass.async_create_task(
            self.coordinator.async_send_area_update(area)
        )
        task.add_done_callback(self._handle_task_exception)

    @callback
    def _route_light_change(
        self,
        entity_id: str,
        new_state: State,
        old_state: State | None,
        context: Context,
    ) -> None:
        """
        Forward a light state change of an area to _async_light_changed.

        Only a change from one valid state to another valid state of a light
        assigned to an area goes through; changes to unavailable/unknown do
        not. An attribute-only change of a light that stays on (brightness,
        color temperature, color) goes to _route_light_adjustment instead,
        the cloud capture alone (TK-991); any other attribute-only change is
        dropped. Any change of state first drops the adjustment still pending
        for that light. A light change never updates an area, never goes
        through the debounce and never evaluates rules: area activity and
        lighting behave exactly as before. A change made by Linus Brain is
        first recorded in its action log (_record_brain_action, TK-992).
        """
        self._record_brain_action(entity_id, new_state, old_state, context)

        if old_state and old_state.state == new_state.state:
            if new_state.state == STATE_ON and self.light_learning:
                self._route_light_adjustment(entity_id, new_state, old_state, context)
            return

        if self.light_learning:
            self.light_learning.cancel_adjustment(entity_id)

        if not is_state_valid(new_state):
            _LOGGER.debug(
                f"Ignoring {entity_id}: transition to invalid state {new_state.state}"
            )
            return

        area_id = self.coordinator.area_manager.get_entity_area(entity_id)
        if not area_id:
            _LOGGER.debug(f"Light {entity_id} has no area, ignoring its change")
            return

        task = self.hass.async_create_task(
            self._async_light_changed(entity_id, area_id, new_state, old_state, context)
        )
        task.add_done_callback(self._handle_task_exception)

    @callback
    def _record_brain_action(
        self,
        entity_id: str,
        new_state: State,
        old_state: State | None,
        context: Context,
    ) -> None:
        """
        Record a light change made by Linus Brain in its action log (TK-992).

        off -> on is a turn_on, on -> off a turn_off, on -> on with another
        brightness a brightness change, each with the id of the Brain call
        that caused it: a brightness change of the same call as the area's
        entry (a turn_on reaching its brightness) keeps that entry. Nothing is
        recorded without a rule
        engine, for a change Linus Brain did not cause (own_command_id), for a
        missing or invalid state, for a light group (its members decide, as in
        RuleEngine) or for a light without area.
        """
        rule_engine = self.coordinator.rule_engine
        if rule_engine is None:
            return
        command_id = rule_engine.action_executor.own_command_id(context)
        if command_id is None:
            return
        if old_state is None or not is_state_valid(new_state):
            return
        if new_state.attributes.get("entity_id"):
            return
        if old_state.state == STATE_OFF and new_state.state == STATE_ON:
            kind = BRAIN_TURN_ON
        elif old_state.state == STATE_ON and new_state.state == STATE_OFF:
            kind = BRAIN_TURN_OFF
        elif (
            old_state.state == STATE_ON
            and new_state.state == STATE_ON
            and old_state.attributes.get("brightness")
            != new_state.attributes.get("brightness")
        ):
            kind = BRAIN_BRIGHTNESS
        else:
            return
        area_id = self.coordinator.area_manager.get_entity_area(entity_id)
        if not area_id:
            return
        self.coordinator.brain_action_log.record(area_id, kind, command_id)
        _LOGGER.debug(f"Linus Brain {kind} of {entity_id} recorded in {area_id}")

    @callback
    def _route_light_adjustment(
        self,
        entity_id: str,
        new_state: State,
        old_state: State,
        context: Context,
    ) -> None:
        """
        Hand a user's adjustment of a light already on to the cloud capture.

        Dropped when no user made it (Linus Brain's own commands and
        automations carry no user_id), when the tracked attributes did not
        change (a device update repeating its value) or when the light has no
        area. Never reaches the rule engine, the lux jump meter nor the area
        activity.
        """
        if self.light_learning is None:
            return
        if not self.light_learning._is_manual_action(context):
            _LOGGER.debug(f"Ignoring adjustment of {entity_id}: no user")
            return
        if self.light_learning._build_state_dict(
            old_state
        ) == self.light_learning._build_state_dict(new_state):
            _LOGGER.debug(f"Ignoring update of {entity_id}: no tracked change")
            return
        if not self.coordinator.area_manager.get_entity_area(entity_id):
            _LOGGER.debug(f"Light {entity_id} has no area, ignoring its adjustment")
            return
        self.light_learning.adjustment_changed(entity_id, new_state, old_state, context)

    async def _async_light_changed(
        self,
        entity_id: str,
        area_id: str,
        new_state: State,
        old_state: State | None,
        context: Context,
    ) -> None:
        """
        Handle a state change of a light of an area.

        Single entry point of light changes. The rule engine decides first
        whether a turn-off made by someone else suspends the area's automatic
        lighting (issue #49, RuleEngine.handle_light_change, which tells Linus
        Brain's own commands apart by their Context); the activity sensors are
        refreshed when it does. The change then goes to the cloud capture, with
        its Context passed whole: context.id, context.parent_id (the command
        that caused the change, if any) and context.user_id (the user, if any).

        Args:
            entity_id: The light entity ID
            area_id: The area the light belongs to
            new_state: New state of the light
            old_state: Previous state of the light (may be None)
            context: Context of the state change event
        """
        _LOGGER.debug(
            f"Light {entity_id} in {area_id}: "
            f"{old_state.state if old_state else 'unknown'} -> {new_state.state} "
            f"(context={context.id}, parent={context.parent_id}, "
            f"user={context.user_id})"
        )
        rule_engine = self.coordinator.rule_engine
        if rule_engine is not None and rule_engine.handle_light_change(
            entity_id, area_id, new_state, old_state, context
        ):
            self.coordinator.async_update_listeners()
        if self.light_jump_meter is not None:
            self.light_jump_meter.light_changed(
                entity_id, area_id, new_state, old_state, context
            )
        if self.light_learning:
            await self.light_learning.capture_light_action(
                entity_id, new_state, old_state, context
            )

    def _handle_task_exception(self, task: asyncio.Task[Any]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            _LOGGER.debug("Task was cancelled")
        except Exception as err:
            _LOGGER.exception(f"Task raised exception: {err}")

    async def async_start_listening(self) -> None:
        """
        Start listening to state changes.

        This registers the event listener with Home Assistant's event bus.
        """
        _LOGGER.info("Starting event listener for Linus Brain")

        # Listen to all state changes and filter in the callback
        # This is more efficient than subscribing to individual entities
        remove_listener = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._async_state_changed_listener
        )

        self._listeners.append(remove_listener)

        # Log monitored entities summary
        from homeassistant.helpers import entity_registry as er

        from .area_manager import get_monitored_domains

        monitored_domains = get_monitored_domains()
        ent_reg = er.async_get(self.hass)

        monitored_entities = []

        for state in self.hass.states.async_all():
            entity_id = state.entity_id

            # Skip Linus Brain's own entities
            if entity_id.startswith(("sensor.linus_brain_", "switch.linus_brain_")):
                continue

            domain = split_entity_id(entity_id)[0]

            # Check if domain is monitored
            if domain not in monitored_domains:
                continue

            # Check if would be processed
            if self._should_process_entity(entity_id, state):
                area = self.coordinator.area_manager.get_entity_area(entity_id)
                if area:
                    device_class = state.attributes.get(
                        "original_device_class"
                    ) or state.attributes.get("device_class")
                    if not device_class:
                        entity_entry = ent_reg.async_get(entity_id)
                        if entity_entry:
                            device_class = (
                                entity_entry.original_device_class
                                or entity_entry.device_class
                            )

                    monitored_entities.append(
                        {
                            "entity_id": entity_id,
                            "domain": domain,
                            "device_class": device_class,
                            "area": area,
                        }
                    )

        # Log summary by area
        by_area: dict[str, list[JsonDict]] = {}
        for entity_info in monitored_entities:
            area = entity_info["area"]
            # Type guard: area should always be a string from entity_info
            if not isinstance(area, str):
                continue
            if area not in by_area:
                by_area[area] = []
            by_area[area].append(entity_info)

        _LOGGER.info(
            f"Monitoring {len(monitored_entities)} entities across {len(by_area)} areas"
        )
        for area, entities in sorted(by_area.items()):
            _LOGGER.debug(f"  {area}: {len(entities)} entities")

        _LOGGER.info("Event listener started successfully")

    async def async_stop_listening(self) -> None:
        """
        Stop listening to state changes.

        This is called during integration unload to clean up listeners.
        """
        _LOGGER.info("Stopping event listener for Linus Brain")

        # Remove all registered listeners
        for remove_listener in self._listeners:
            remove_listener()

        self._listeners.clear()
        self._last_update_times.clear()

        # Cancel any pending deferred updates
        cancelled_count = self._debounce_manager.cancel_all()
        if cancelled_count > 0:
            _LOGGER.debug(f"Cancelled {cancelled_count} pending debounced updates")

        # A manual adjustment still within its window is dropped, never sent
        if self.light_learning:
            self.light_learning.cancel_all_adjustments()

        _LOGGER.info("Event listener stopped successfully")

    def get_stats(self) -> JsonDict:
        """
        Get statistics about the event listener.

        Returns:
            Dictionary with listener statistics
        """
        return {
            "active_listeners": len(self._listeners),
            "monitored_areas": len(self._last_update_times),
            "debounce_interval": self._debounce_interval,
        }
