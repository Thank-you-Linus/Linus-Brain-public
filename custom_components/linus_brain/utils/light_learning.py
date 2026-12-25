"""
Light Learning Module for Linus Brain

This module captures manual light actions with environmental context for AI learning.

Key responsibilities:
- Detect manual light state changes (vs automated)
- Collect environmental context (presence, illuminance, sun elevation)
- Format and send light actions to Supabase
- Support for turn_on, turn_off, brightness, color_temp, color actions
- Send nothing, buffer nothing and drop the buffer while the home refuses the
  manual_actions category (TK-996)
- Group the values of one manual adjustment of a light already on (a slider
  dragged, TK-991) per light in a sliding window of
  LIGHT_ADJUSTMENT_WINDOW_SECONDS, re-armed by each new value, then capture it
  once: its state before the first value and its final value, through the same
  path (payload, consent barrier, buffer) as the other manual actions. A
  gesture back to where it started sends nothing; one still pending when the
  light leaves "on" or the integration unloads is dropped, never sent.
- Mark each manual action sent with `is_brain_correction` (TK-992): whether
  it goes against Linus Brain's last light action in its area, within
  BRAIN_CORRECTION_WINDOW_SECONDS (coordinator.brain_action_log). A turn-on or
  turn-off is compared at the time it is captured; a grouped adjustment at the
  time of its first value (`started_at`), not at its send 3 s later.

The color temperature always leaves in mireds (`color_temp`), read from
`color_temp` or derived from `color_temp_kelvin` (_color_temp_mireds): the
payload sent to the cloud keeps the same fields.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import Context, HomeAssistant, State, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ..const import (
    CONSENT_MANUAL_ACTIONS,
    IDENTITY_BLOCKING_STATES,
    LIGHT_ADJUSTMENT_WINDOW_SECONDS,
)
from .consent import category_withdrawn_at

_LOGGER = logging.getLogger(__name__)


def _color_temp_mireds(state: State) -> Any:
    """
    Return the color temperature of a light state in mireds, or None.

    `color_temp` (mireds) when the state carries it, else derived from
    `color_temp_kelvin` when that is above zero.
    """
    color_temp = state.attributes.get("color_temp")
    if color_temp is not None:
        return color_temp
    kelvin = state.attributes.get("color_temp_kelvin")
    if isinstance(kelvin, (int, float)) and kelvin > 0:
        return round(1_000_000 / kelvin)
    return None


@dataclass
class _Adjustment:
    """A manual adjustment of a light still within its window."""

    # State before the first value of the gesture, frozen
    before: State
    # Last value received
    last: State
    # Context of the last user event
    context: Context
    # Time of the first value of the gesture on the BrainActionLog clock, frozen
    started_at: float
    # Cancels the pending flush
    cancel: Callable[[], None]


class LightLearning:
    """
    Captures manual light actions with context for AI pattern learning.

    This class:
    - Identifies manual vs automated light actions
    - Collects environmental context (presence, illuminance, sun)
    - Sends structured data to Supabase for AI analysis
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: Any,
    ) -> None:
        """
        Initialize the light learning module.

        Args:
            hass: Home Assistant instance
            coordinator: LinusBrainCoordinator instance
        """
        self.hass = hass
        self.coordinator = coordinator
        # Manual adjustments still within their window, per entity_id
        self._adjustments: dict[str, _Adjustment] = {}

    @callback
    def adjustment_changed(
        self,
        entity_id: str,
        new_state: State,
        old_state: State,
        context: Context,
    ) -> None:
        """
        Record one value of a manual adjustment of a light already on.

        The first value of a gesture freezes its state before; each value
        replaces the last one and re-arms the window. The caller only passes
        user events of a light of an area whose tracked attributes changed.

        Args:
            entity_id: The light entity ID
            new_state: New state of the light (on)
            old_state: Previous state of the light (on)
            context: Context of the user event
        """
        pending = self._adjustments.get(entity_id)
        if pending is not None:
            pending.cancel()
            before = pending.before
            started_at = pending.started_at
        else:
            before = old_state
            started_at = self.coordinator.brain_action_log.now()

        adjustment = _Adjustment(
            before=before,
            last=new_state,
            context=context,
            started_at=started_at,
            cancel=lambda: None,
        )

        @callback
        def _flush(_now: Any) -> None:
            # This exact adjustment, not whatever holds the key when the task
            # runs: a value arriving between this callback and its task
            # replaces the entry and must wait for its own window
            self.hass.async_create_task(self._async_flush(entity_id, adjustment))

        adjustment.cancel = async_call_later(
            self.hass, LIGHT_ADJUSTMENT_WINDOW_SECONDS, _flush
        )
        self._adjustments[entity_id] = adjustment

    async def _async_flush(self, entity_id: str, adjustment: _Adjustment) -> None:
        """
        Capture the adjustment of a light once its window has expired.

        Only the adjustment whose window expired removes and sends itself: one
        that a newer value has since replaced (or that was dropped) sends
        nothing, and the newer one keeps its own window.
        """
        if self._adjustments.get(entity_id) is not adjustment:
            return
        del self._adjustments[entity_id]
        if self._build_state_dict(adjustment.before) == self._build_state_dict(
            adjustment.last
        ):
            _LOGGER.debug(
                f"Adjustment of {entity_id} back to where it started, not sent"
            )
            return
        await self.capture_light_action(
            entity_id,
            adjustment.last,
            adjustment.before,
            adjustment.context,
            at=adjustment.started_at,
        )

    @callback
    def cancel_adjustment(self, entity_id: str) -> None:
        """Drop the pending adjustment of a light, which is then never sent."""
        adjustment = self._adjustments.pop(entity_id, None)
        if adjustment is not None:
            adjustment.cancel()
            _LOGGER.debug(f"Pending adjustment of {entity_id} dropped")

    @callback
    def cancel_all_adjustments(self) -> None:
        """Drop every pending adjustment (unload): none of them is sent."""
        for adjustment in self._adjustments.values():
            adjustment.cancel()
        self._adjustments.clear()

    def get_pending_count(self) -> int:
        """
        Return the number of buffered light actions awaiting replay.

        Synchronous and side-effect free.
        """
        return int(self.coordinator.light_action_buffer.get_pending_count())

    async def async_replay_pending_actions(self) -> bool:
        """
        Replay buffered light actions through the cloud client.

        A refused manual_actions category (TK-996) empties the buffer
        instead: an action captured before the refusal never leaves after it.

        Returns:
            True only if no action remains pending after the replay
        """
        if not self.coordinator.supabase_client.category_allowed(
            CONSENT_MANUAL_ACTIONS
        ):
            await self.coordinator.light_action_buffer.async_purge()
            return self.get_pending_count() == 0
        # Queued at or before the last withdrawal: never sent (TK-996)
        await self.coordinator.light_action_buffer.async_drop_queued_before(
            category_withdrawn_at(
                getattr(self.coordinator, "config_entry", None),
                CONSENT_MANUAL_ACTIONS,
            )
        )
        await self.coordinator.light_action_buffer.async_replay_pending(
            self.coordinator.supabase_client.send_light_action
        )
        return self.get_pending_count() == 0

    def _is_manual_action(self, context: Context) -> bool:
        """
        Determine if a light action was triggered manually by a user.

        Manual actions have a user_id in the context, while automated actions
        (from automations, scenes, scripts) do not.

        Args:
            context: The event context

        Returns:
            True if manual action, False if automated
        """
        return context.user_id is not None

    def _determine_action_type(self, new_state: State, old_state: State | None) -> str:
        """
        Determine the type of light action that occurred.

        Args:
            new_state: New state of the light
            old_state: Previous state of the light

        Returns:
            Action type: turn_on, turn_off, brightness, color_temp, or color
        """
        if new_state.state == "off":
            return "turn_off"

        if not old_state or old_state.state == "off":
            return "turn_on"

        old_brightness = old_state.attributes.get("brightness")
        new_brightness = new_state.attributes.get("brightness")

        old_color_temp = _color_temp_mireds(old_state)
        new_color_temp = _color_temp_mireds(new_state)

        old_rgb_color = old_state.attributes.get("rgb_color")
        new_rgb_color = new_state.attributes.get("rgb_color")

        old_hs_color = old_state.attributes.get("hs_color")
        new_hs_color = new_state.attributes.get("hs_color")

        # A light that does both color and color temperature recomputes its
        # rgb_color and hs_color when its temperature changes: in color_temp
        # mode, the temperature decides first
        if (
            new_state.attributes.get("color_mode") == "color_temp"
            and old_color_temp != new_color_temp
            and new_color_temp is not None
        ):
            return "color_temp"

        if old_rgb_color != new_rgb_color and new_rgb_color is not None:
            return "color"

        if old_hs_color != new_hs_color and new_hs_color is not None:
            return "color"

        if old_color_temp != new_color_temp and new_color_temp is not None:
            return "color_temp"

        if old_brightness != new_brightness and new_brightness is not None:
            return "brightness"

        return "turn_on"

    def _build_state_dict(self, state: State) -> dict[str, Any]:
        """
        Build a dictionary representation of light state.

        Args:
            state: The light state object

        Returns:
            Dictionary with state information
        """
        state_dict = {
            "state": state.state,
        }

        if state.state == "on":
            brightness = state.attributes.get("brightness")
            if brightness is not None:
                state_dict["brightness"] = brightness

            color_temp = _color_temp_mireds(state)
            if color_temp is not None:
                state_dict["color_temp"] = color_temp

            rgb_color = state.attributes.get("rgb_color")
            if rgb_color is not None:
                state_dict["rgb_color"] = rgb_color

            hs_color = state.attributes.get("hs_color")
            if hs_color is not None:
                state_dict["hs_color"] = hs_color

        return state_dict

    async def capture_light_action(
        self,
        entity_id: str,
        new_state: State,
        old_state: State | None,
        context: Context,
        at: float | None = None,
    ) -> None:
        """
        Capture a light action with environmental context and send to Supabase.

        This is the main entry point called by the event listener when a light
        state change is detected.

        Args:
            entity_id: The light entity ID
            new_state: New state of the light
            old_state: Previous state of the light (may be None)
            context: Event context containing user_id and other metadata
            at: When the action started, on the BrainActionLog clock, to tell
                whether it corrects Linus Brain (default: now); a grouped
                adjustment passes the time of its first value
        """
        try:
            # Check if this is a manual action
            is_manual = self._is_manual_action(context)

            if not is_manual:
                _LOGGER.debug(f"Skipping automated action for {entity_id}")
                return

            # Refused category (TK-996): stop before the identity, so nothing
            # is built, buffered, nor sent (last seen included)
            if not self.coordinator.supabase_client.category_allowed(
                CONSENT_MANUAL_ACTIONS
            ):
                _LOGGER.debug(
                    f"Skipping light action of {entity_id}: category "
                    f"{CONSENT_MANUAL_ACTIONS} not accepted"
                )
                return

            # Determine action type
            action_type = self._determine_action_type(new_state, old_state)

            _LOGGER.debug(
                f"Capturing light action: {entity_id} - {action_type} "
                f"(manual={is_manual})"
            )

            # Get the area for this light
            area_id = self.coordinator.area_manager.get_entity_area(entity_id)
            if not area_id:
                _LOGGER.debug(
                    f"Light {entity_id} has no area, skipping learning capture"
                )
                return

            area = self.coordinator.area_manager._area_registry.async_get_area(area_id)
            if not area:
                _LOGGER.debug(f"Area {area_id} not found for light {entity_id}")
                return

            area_name = area.name

            # Does it undo Linus Brain's last light action in this area?
            is_brain_correction = self.coordinator.brain_action_log.is_correction(
                area_id, action_type, at
            )

            # Collect environmental context
            presence_detected = self.coordinator.area_manager.get_area_presence_binary(
                area_id
            )

            # Read the current activity without re-evaluating it: a light
            # change must leave the area state and its pending timeouts alone
            activity = self.coordinator.activity_tracker.get_activity(area_id)
            activity_duration = self.coordinator.activity_tracker.get_activity_duration(
                area_id
            )

            illuminance = self.coordinator.area_manager.get_area_illuminance(area_id)

            sun_elevation = self.coordinator.area_manager.get_sun_elevation()

            # Get timestamp info — heure LOCALE de Home Assistant : `hour` et
            # `day_of_week` partent vers Supabase comme features d'apprentissage,
            # `dt_util.utcnow()` décalerait l'heure murale apprise de 1 à 2 h en France.
            now = dt_util.now()
            hour = now.hour
            day_of_week = now.weekday()

            # Get instance ID (ensure we have one)
            try:
                instance_id = await self.coordinator.get_or_create_instance_id()
            except Exception as err:
                # Refused identity / no consent: already reported once, at the
                # transition; one warning per light action would flood the log.
                log = (
                    _LOGGER.debug
                    if self.coordinator.identity_state in IDENTITY_BLOCKING_STATES
                    else _LOGGER.warning
                )
                log(f"No instance ID for light action, not sent: {err}")
                return

            # Build payload
            payload = {
                "instance_id": instance_id,
                "area_id": area_id,
                "area": area_name,
                "action_type": action_type,
                "entity_id": entity_id,
                "old_state": self._build_state_dict(old_state) if old_state else None,
                "new_state": self._build_state_dict(new_state),
                "activity": activity,
                "activity_duration": round(activity_duration, 1),
                "presence_detected": presence_detected,
                "illuminance": illuminance,
                "sun_elevation": sun_elevation,
                "hour": hour,
                "day_of_week": day_of_week,
                "is_manual": is_manual,
                "is_brain_correction": is_brain_correction,
                "context_id": context.id,
            }

            # Send to Supabase; buffer locally when not acknowledged
            acked = False
            try:
                acked = await self.coordinator.supabase_client.send_light_action(
                    payload
                )
            except Exception as err:
                _LOGGER.warning(
                    f"Light action send failed for {entity_id}, buffering: {err}"
                )
            if not acked:
                # Consent re-read under the buffer's lock: a refusal that came
                # during the send is never buffered after its purge (TK-996)
                client = self.coordinator.supabase_client
                await self.coordinator.light_action_buffer.async_enqueue(
                    payload,
                    accepted=lambda: client.category_allowed(CONSENT_MANUAL_ACTIONS),
                )

            _LOGGER.info(
                f"Captured light action: {entity_id} ({action_type}) "
                f"in {area_name} - manual={is_manual}"
            )

        except Exception as err:
            _LOGGER.error(f"Error capturing light action for {entity_id}: {err}")
