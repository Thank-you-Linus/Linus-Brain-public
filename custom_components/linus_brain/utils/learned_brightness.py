"""
Turn-on brightness learned per area for Linus Brain (TK-994).

The cloud deduces, for each area, a preferred turn-on brightness from the
manual brightness adjustments Brain sends (TK-991), with the rule of
migrations/2026-12-24_00-00_learned_turn_on_brightness. This module reads it
and hands it to the AreaManager, where the household's own value always wins.

Key responsibilities:
- Read the learned values (SupabaseClient.fetch_learned_turn_on_brightness)
  at setup, every hour, at the Sync button and when the cloud comes back,
  only with the trust contract accepted and an instance known: without them,
  no I/O at all
- Keep the last known values when the read gives None (cloud unreachable,
  migration absent): nothing changes, the next read tries again
- On a fresh answer, set each area's learned value and forget the areas the
  cloud no longer returns, then send SIGNAL_TURN_ON_BRIGHTNESS_UPDATED so each
  area's number entity shows the applied value again
- Let an entity hand back a learned value restored after a restart, applied
  only with consent and while no fresher value came from the cloud
"""

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from ..const import (
    LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS,
    SIGNAL_TURN_ON_BRIGHTNESS_UPDATED,
)

_LOGGER = logging.getLogger(__name__)


class LearnedTurnOnBrightness:
    """Owner of the learned turn-on brightness of one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: Any,
        area_manager: Any,
        consent_given: bool,
    ) -> None:
        """
        Initialize the reader.

        Args:
            hass: Home Assistant instance
            coordinator: LinusBrainCoordinator (Supabase client, instance id)
            area_manager: AreaManager holding the values the rule engine reads
            consent_given: True when the trust contract is accepted
        """
        self.hass = hass
        self.coordinator = coordinator
        self.area_manager = area_manager
        self.consent_given = consent_given
        # True once the cloud answered in this run: a restored value is older
        self._loaded_from_cloud = False

    async def async_refresh(self) -> bool:
        """
        Read the learned values and apply them.

        Returns:
            True when the cloud answered and the values were applied; False
            when nothing was read (no consent, no instance, or the read gave
            None): the last known values stay applied.
        """
        if not self.consent_given or not self.coordinator.instance_id:
            _LOGGER.debug(
                "Learned turn-on brightness not read: no consent or no instance"
            )
            return False

        learned = (
            await self.coordinator.supabase_client.fetch_learned_turn_on_brightness()
        )
        if learned is None:
            _LOGGER.debug(
                "Learned turn-on brightness unavailable: last known values kept"
            )
            return False

        for area_id in self.area_manager.learned_turn_on_brightness_areas() - set(
            learned
        ):
            self.area_manager.set_learned_turn_on_brightness(area_id, None)
        for area_id, brightness in learned.items():
            self.area_manager.set_learned_turn_on_brightness(area_id, brightness)
        self._loaded_from_cloud = True
        _LOGGER.debug(f"Learned turn-on brightness applied in {len(learned)} area(s)")
        async_dispatcher_send(self.hass, SIGNAL_TURN_ON_BRIGHTNESS_UPDATED)
        return True

    def restore(self, area_id: str, value: Any) -> None:
        """
        Apply a learned value an entity restored after a restart.

        Only with consent, and only while the cloud has not answered in this
        run nor the area holds a learned value already (both are fresher).
        """
        if value is None or not self.consent_given or self._loaded_from_cloud:
            return
        if self.area_manager.get_learned_turn_on_brightness(area_id) is not None:
            return
        self.area_manager.set_learned_turn_on_brightness(area_id, value)

    def async_track_hourly(self) -> Any:
        """Read the values every LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS.

        Returns the unsubscribe callback (to pass to entry.async_on_unload).
        """

        async def _refresh(_now: Any = None) -> None:
            await self.async_refresh()

        return async_track_time_interval(
            self.hass,
            _refresh,
            timedelta(seconds=LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS),
        )
