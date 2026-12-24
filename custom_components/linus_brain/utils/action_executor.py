"""
Action executor for automation rules.

Executes Home Assistant service calls when rule conditions are met.
Supports light control, scene activation, and generic service calls.

Key responsibilities:
- Resolve generic selectors and call Home Assistant services
- Pass a Context it creates to every service call and remember its id, so a
  later state change caused by Linus Brain can be told apart from an external
  one (is_own_context)
- Turn lights on at the brightness the caller gives (the area's setting, issue
  public#5) instead of the app's, leaving the lights already on as they are
"""

import logging
from collections import OrderedDict
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode
from homeassistant.const import ATTR_ENTITY_ID, STATE_ON
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .entity_resolver import EntityResolver
from .state_validator import is_state_valid

_LOGGER = logging.getLogger(__name__)

# Bound of the remembered contexts: oldest ids are forgotten first
OWN_CONTEXTS_MAX_ENTRIES = 256


class ActionExecutor:
    """
    Executes automation actions (service calls).

    Supports various action types:
    - service: Generic service call
    - device: Device-specific action (future)
    - scene: Scene activation
    """

    def __init__(self, hass: HomeAssistant, entity_resolver: EntityResolver) -> None:
        """
        Initialize the action executor.

        Args:
            hass: Home Assistant instance
            entity_resolver: Entity resolver for generic selectors
        """
        self.hass = hass
        self.entity_resolver = entity_resolver
        self._own_context_ids: OrderedDict[str, None] = OrderedDict()

    def _new_context(self) -> Context:
        """Create a Context for a service call of Linus Brain and remember it."""
        context = Context()
        self._own_context_ids[context.id] = None
        while len(self._own_context_ids) > OWN_CONTEXTS_MAX_ENTRIES:
            self._own_context_ids.popitem(last=False)
        return context

    def is_own_context(self, context: Context | None) -> bool:
        """
        Tell whether a state change was caused by one of Linus Brain's calls.

        A change made directly by the call carries its context id; a change
        made further down (a group fanning out to its members, a script)
        carries it as parent_id. Only the last OWN_CONTEXTS_MAX_ENTRIES calls
        are remembered.

        Args:
            context: Context of the state change event

        Returns:
            True if context.id or context.parent_id is one of Linus Brain's
        """
        return self.own_command_id(context) is not None

    def own_command_id(self, context: Context | None) -> str | None:
        """
        The id of the Linus Brain call that caused a state change, if any.

        Every light changed by one call (its entity ids, a group's members, a
        script's steps) carries that call's Context as id or parent_id, so two
        changes share this id only when one call caused both.

        Args:
            context: Context of the state change event

        Returns:
            context.id or context.parent_id, whichever is one of Linus Brain's
            calls (context.id first); None otherwise
        """
        if context is None:
            return None
        if context.id in self._own_context_ids:
            return context.id
        if context.parent_id in self._own_context_ids:
            return context.parent_id
        return None

    async def execute_actions(
        self,
        actions: list[dict[str, Any]],
        area_id: str,
        context_id: str | None = None,
        current_activity: str | None = None,
        previous_activity: str | None = None,
        turn_on_brightness_pct: int | None = None,
        relight_lit_lights: bool = False,
    ) -> bool:
        """
        Execute a list of actions.

        Args:
            actions: List of action dictionaries
            area_id: Area context for entity resolution
            context_id: Optional context ID for tracking
            current_activity: Current activity for selective dimming
            previous_activity: Previous activity for transition detection
            turn_on_brightness_pct: Brightness every turn-on of a light runs at
                (see _is_turn_on), whatever the action's; None keeps the action
            relight_lit_lights: With turn_on_brightness_pct, set the lights
                already on to it too, instead of leaving them as they are

        Returns:
            True if all actions executed successfully
        """
        if not actions:
            _LOGGER.debug("No actions to execute")
            return True

        success_count = 0
        for action in actions:
            try:
                resolved_action = self._resolve_action(action, area_id)
                await self._execute_single_action(
                    resolved_action,
                    context_id,
                    current_activity,
                    previous_activity,
                    turn_on_brightness_pct,
                    relight_lit_lights,
                )
                success_count += 1

            except Exception as err:
                _LOGGER.error(f"Failed to execute action {action}: {err}")

        _LOGGER.debug(f"Executed {success_count}/{len(actions)} actions successfully")
        return success_count == len(actions)

    async def _execute_single_action(
        self,
        action: dict[str, Any],
        context_id: str | None = None,
        current_activity: str | None = None,
        previous_activity: str | None = None,
        turn_on_brightness_pct: int | None = None,
        relight_lit_lights: bool = False,
    ) -> None:
        """
        Execute a single action.

        Supports filter_entities_by_state for filtering entities by their current state.

        Args:
            action: Action dictionary with service and data
            context_id: Optional context ID
            current_activity: Current activity for selective dimming
            previous_activity: Previous activity for transition detection
            turn_on_brightness_pct: See execute_actions
            relight_lit_lights: See execute_actions

        Raises:
            HomeAssistantError: If action execution fails
        """
        service = action.get("service")

        if not service:
            raise HomeAssistantError("Action missing 'service' field")

        domain, service_name = self._parse_service(service)

        # A copy: the action is the stored app's own dict (shallow copy in
        # _resolve_action), so writing entity_id into it changed the app.
        service_data = dict(action.get("data", {}))
        target = action.get("target", {})

        if target:
            service_data.update(target)

        entity_id = action.get("entity_id")
        if entity_id:
            service_data["entity_id"] = entity_id

        # Handle entity state filtering (e.g. a rule that should only nudge
        # brightness on lights already ON — entity_resolver.py used to route
        # light "all" actions through Linus Brain's own light group entity,
        # which did this filtering internally; that group entity moved to
        # Linus Dashboard, so this is now the only place that filtering happens)
        if "filter_entities_by_state" in action:
            required_state = action["filter_entities_by_state"]
            entity_id_val = service_data.get("entity_id", [])

            filtered_entities = self._filter_entities_by_state(
                entity_id_val, required_state
            )
            if not filtered_entities:
                _LOGGER.debug(
                    f"Skipping action: no entities in state '{required_state}'"
                )
                return
            service_data["entity_id"] = filtered_entities
            _LOGGER.debug(
                f"Filtered entities: {len(filtered_entities)} in state '{required_state}'"
            )

        # A turn-on runs at the area's brightness, whatever the app's (issue
        # public#5), and leaves the lights already on as they are. A group is
        # expanded first: its state is on as soon as one member is. An on/off
        # light keeps the brightness, HA drops it (filter_turn_on_params)
        if turn_on_brightness_pct is not None and self._is_turn_on(
            domain, service_name, action, service_data
        ):
            if "entity_id" in service_data:
                targets = self._expand_groups(service_data["entity_id"])
                if not relight_lit_lights:
                    targets = self._drop_lit(targets)
                if not targets:
                    _LOGGER.debug("Skipping turn-on: every light is already on")
                    return
                service_data["entity_id"] = targets
            service_data.pop(ATTR_BRIGHTNESS, None)
            service_data["brightness_pct"] = turn_on_brightness_pct

        # HA turns a negative step into a turn_off on an on/off light, on a light
        # at or below the step and on a light of unknown brightness. A group would
        # send its average back to every member, so it is expanded first.
        if (
            domain == "light"
            and service_name == "turn_on"
            and self._is_brightness_decrease(service_data)
        ):
            targets = self._expand_groups(service_data.get("entity_id", []))
            if "filter_entities_by_state" in action:
                targets = self._filter_entities_by_state(
                    targets, action["filter_entities_by_state"]
                )
            dimmable = self._drop_non_dimmable(targets)
            if not dimmable:
                _LOGGER.debug("Skipping brightness decrease: no dimmable light")
                return
            kept = self._drop_at_floor(dimmable, service_data)
            if not kept:
                _LOGGER.debug(
                    "Skipping brightness decrease: every light at or below the step"
                )
                return
            service_data["entity_id"] = kept

        _LOGGER.debug(
            f"Calling service {domain}.{service_name} with data: {service_data}"
        )

        await self.hass.services.async_call(
            domain,
            service_name,
            service_data,
            blocking=True,
            context=self._new_context(),
        )

    def _resolve_action(
        self,
        action: dict[str, Any],
        area_id: str,
    ) -> dict[str, Any]:
        """
        Resolve generic action selectors to concrete entity_ids.

        Args:
            action: Action with generic selectors or explicit entity_id
            area_id: Area context for resolution

        Returns:
            Resolved action with entity_id
        """
        if "entity_id" in action or "target" in action:
            return action

        if "domain" not in action:
            return action

        domain = action.get("domain")
        area = action.get("area")

        if not domain:
            _LOGGER.warning(f"Action missing domain: {action}")
            return action

        target_area_id = area_id if area == "current" or area is None else area

        entity_ids = self.entity_resolver.resolve_entity(
            domain=domain,
            area_id=target_area_id,
            strategy="all",
        )

        if not entity_ids:
            _LOGGER.warning(
                f"Cannot resolve action: domain={domain}, area={target_area_id}"
            )
            return action

        resolved_action = action.copy()
        resolved_action["entity_id"] = self._drop_redundant_groups(entity_ids)

        del resolved_action["domain"]
        if "area" in resolved_action:
            del resolved_action["area"]

        _LOGGER.debug(f"Resolved action: domain={domain} → entity_id={entity_ids}")

        return resolved_action

    def _drop_redundant_groups(self, entity_ids: list[str] | str) -> list[str]:
        """
        Remove groups whose members are all targeted already.

        An area resolves to its lights and to the Linus Dashboard group holding
        them: a group receiving a relative step sends every member the group's
        average, which overrides the step each member just received, and relights
        an on/off member the step was keeping away from.

        Args:
            entity_ids: Single entity_id or list of resolved entity_ids

        Returns:
            The entity_ids without the groups they already cover
        """
        if isinstance(entity_ids, str):
            entity_ids = [entity_ids]

        targeted = set(entity_ids)
        kept = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            members = state.attributes.get(ATTR_ENTITY_ID) if state else None
            if (
                isinstance(members, list | tuple | set | frozenset)
                and members
                and targeted.issuperset(members)
            ):
                continue
            kept.append(entity_id)
        return kept

    def _expand_groups(self, entity_ids: list[str] | str) -> list[str]:
        """
        Replace each group by its members, recursively, without duplicates.

        Used for a brightness decrease only: HA steps a group from its average
        brightness and the group sends the result to every member, which would
        raise a weak member or turn every member off.

        Args:
            entity_ids: Single entity_id or list of entity_ids

        Returns:
            The entity_ids with groups replaced by their members, in order
        """
        if isinstance(entity_ids, str):
            entity_ids = [entity_ids]

        expanded: list[str] = []
        seen: set[str] = set()

        def visit(entity_id: str) -> None:
            if entity_id in seen:
                return
            seen.add(entity_id)
            state = self.hass.states.get(entity_id)
            members = state.attributes.get(ATTR_ENTITY_ID) if state else None
            if isinstance(members, list | tuple | set | frozenset) and members:
                ordered = (
                    members if isinstance(members, list | tuple) else sorted(members)
                )
                for member in ordered:
                    visit(member)
                return
            expanded.append(entity_id)

        for entity_id in entity_ids:
            visit(entity_id)
        return expanded

    @staticmethod
    def _brightness_after_step(brightness: Any, service_data: dict[str, Any]) -> int:
        """
        Brightness HA gives a light for a relative step, before clamping.

        Copies homeassistant.components.light.async_handle_light_on_service
        (HA 2026.2.3): an unknown or zero brightness counts as 0, and a result
        of 0 or less makes HA turn the light off.
        """
        current = brightness if isinstance(brightness, int | float) else 0
        if "brightness_step" in service_data:
            return int(current + int(service_data["brightness_step"]))
        brightness_pct = round(current / 255 * 100)
        return round(
            (brightness_pct + float(service_data["brightness_step_pct"])) / 100 * 255
        )

    def _drop_at_floor(
        self, entity_ids: list[str] | str, service_data: dict[str, Any]
    ) -> list[str]:
        """
        Remove lights a negative step would turn off.

        Args:
            entity_ids: Single entity_id or list of entity_ids
            service_data: The light.turn_on data holding the step

        Returns:
            List of entity_ids the step leaves on
        """
        if isinstance(entity_ids, str):
            entity_ids = [entity_ids]

        kept = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            brightness = (
                state.attributes.get(ATTR_BRIGHTNESS)
                if state and state.state == "on"
                else None
            )
            if self._brightness_after_step(brightness, service_data) <= 0:
                _LOGGER.debug(
                    f"Not dimming {entity_id}: brightness at or below the step"
                )
                continue
            kept.append(entity_id)
        return kept

    @staticmethod
    def _is_turn_on(
        domain: str,
        service_name: str,
        action: dict[str, Any],
        service_data: dict[str, Any],
    ) -> bool:
        """
        Tell whether a call turns lights on at a brightness of its own.

        A light.turn_on with no relative step and no state filter: a relative
        step (dim by 10%) or a filter (only the lights already on) adjusts the
        lights, it does not turn them on.
        """
        return (
            domain == "light"
            and service_name == "turn_on"
            and "filter_entities_by_state" not in action
            and not any(
                key in service_data
                for key in ("brightness_step", "brightness_step_pct")
            )
        )

    def _drop_lit(self, entity_ids: list[str]) -> list[str]:
        """
        Remove the lights that are on.

        A light whose state is unknown or unavailable stays: as before, the
        turn-on is tried on it.
        """
        kept = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == STATE_ON:
                _LOGGER.debug(f"Not turning on {entity_id}: already on")
                continue
            kept.append(entity_id)
        return kept

    @staticmethod
    def _is_brightness_decrease(service_data: dict[str, Any]) -> bool:
        """Tell whether a light.turn_on call lowers brightness by a relative step."""
        return any(
            isinstance(step := service_data.get(key), int | float) and step < 0
            for key in ("brightness_step", "brightness_step_pct")
        )

    def _drop_non_dimmable(self, entity_ids: list[str] | str) -> list[str]:
        """
        Remove lights that can only be switched on or off.

        Args:
            entity_ids: Single entity_id or list of entity_ids

        Returns:
            List of entity_ids able to change brightness
        """
        if isinstance(entity_ids, str):
            entity_ids = [entity_ids]

        kept = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            modes = state.attributes.get("supported_color_modes") if state else None
            if modes and set(modes) == {ColorMode.ONOFF}:
                _LOGGER.debug(f"Not dimming {entity_id}: on/off light")
                continue
            kept.append(entity_id)
        return kept

    def _parse_service(self, service: str) -> tuple[str, str]:
        """
        Parse service string into domain and service name.

        Args:
            service: Service string (e.g., "light.turn_on")

        Returns:
            Tuple of (domain, service_name)

        Raises:
            HomeAssistantError: If service format is invalid
        """
        parts = service.split(".", 1)

        if len(parts) != 2:
            raise HomeAssistantError(
                f"Invalid service format: {service}. Expected 'domain.service'"
            )

        return parts[0], parts[1]

    def _filter_entities_by_state(
        self, entity_ids: list[str] | str, required_state: str
    ) -> list[str]:
        """
        Filter entities to only those in the required state.

        Args:
            entity_ids: Single entity_id or list of entity_ids
            required_state: Required state (e.g., "on", "off", "playing")

        Returns:
            List of entity_ids in the required state
        """
        if isinstance(entity_ids, str):
            entity_ids = [entity_ids]

        filtered = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if is_state_valid(state) and state.state == required_state:
                filtered.append(entity_id)
            elif not is_state_valid(state):
                _LOGGER.debug(
                    f"Skipping entity {entity_id} with invalid state: {state.state if state else 'None'}"
                )

        return filtered

    def get_referenced_entities(self, actions: list[dict[str, Any]]) -> set[str]:
        """
        Extract all entity IDs referenced in actions.

        Args:
            actions: List of action dictionaries

        Returns:
            Set of entity IDs
        """
        entities = set()

        for action in actions:
            entity_id = action.get("entity_id")
            if entity_id:
                if isinstance(entity_id, str):
                    entities.add(entity_id)
                elif isinstance(entity_id, list):
                    entities.update(entity_id)

            target = action.get("target", {})
            target_entities = target.get("entity_id")
            if target_entities:
                if isinstance(target_entities, str):
                    entities.add(target_entities)
                elif isinstance(target_entities, list):
                    entities.update(target_entities)

        return entities
