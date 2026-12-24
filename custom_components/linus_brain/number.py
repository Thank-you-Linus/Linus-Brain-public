"""
Number platform for Linus Brain.

Provides the per-area brightness of the automatic turn-on
(number.linus_brain_default_brightness_{area}, issue public#5).

Key responsibilities:
- Create one setting per area with a light, the areas that get the
  automatic_lighting switch, at startup and as new lights appear
  (DynamicEntityManager)
- Restore the value after a restart and hand it to the AreaManager, which the
  rule engine reads when lighting turns the area's lights on
- Keep the local value as the only one that decides: the app synced from the
  cloud never changes it, and an unreadable or out-of-range restored value
  falls back to DEFAULT_TURN_ON_BRIGHTNESS_PCT
"""

import logging
from typing import Any

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (  # type: ignore[attr-defined]
    DOMAIN,
    TURN_ON_BRIGHTNESS_MAX_PCT,
    TURN_ON_BRIGHTNESS_MIN_PCT,
    TURN_ON_BRIGHTNESS_STEP_PCT,
    get_area_device_info,
)
from .utils.area_manager import AreaManager, valid_turn_on_brightness
from .utils.device_link import async_link_to_integration_device

_LOGGER = logging.getLogger(__name__)

LIGHT_DOMAIN = "light"


def areas_with_lights(hass: HomeAssistant) -> set[str]:
    """
    Areas holding at least one enabled light that is not Linus Brain's own.

    Same rule as the automatic_lighting switch (switch.py, required_domains):
    the entity's area, or its device's.
    """
    entity_reg = er.async_get(hass)
    device_reg = dr.async_get(hass)
    areas: set[str] = set()
    for entity_id, entity_entry in entity_reg.entities.items():
        if entity_entry.domain != LIGHT_DOMAIN or entity_entry.disabled:
            continue
        if entity_id.startswith(f"{LIGHT_DOMAIN}.{DOMAIN}_"):
            continue
        area_id = entity_entry.area_id
        if not area_id and entity_entry.device_id:
            device = device_reg.async_get(entity_entry.device_id)
            area_id = device.area_id if device else None
        if area_id:
            areas.add(area_id)
    return areas


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """
    Set up the per-area turn-on brightness settings.

    Args:
        hass: Home Assistant instance
        entry: Config entry
        async_add_entities: Callback to add entities
    """
    from .utils.dynamic_entity_manager import DynamicEntityManager

    area_manager: AreaManager = hass.data[DOMAIN][entry.entry_id]["area_manager"]
    created: set[str] = set()

    def _create_entities_for_area(
        area_id: str, area_name: str | None = None
    ) -> list[Any]:
        if area_id in created:
            return []
        created.add(area_id)
        return [DefaultBrightnessNumber(hass, entry, area_manager, area_id)]

    entities: list[Any] = []
    for area_id in sorted(areas_with_lights(hass)):
        entities.extend(_create_entities_for_area(area_id))
    if entities:
        async_add_entities(entities)
    _LOGGER.info(f"Added {len(entities)} Linus Brain turn-on brightness settings")

    dynamic_manager = DynamicEntityManager(
        hass=hass,
        entry=entry,
        async_add_entities=async_add_entities,
        platform_name="default_brightness",
        monitored_domains=[LIGHT_DOMAIN],
        monitored_device_classes=None,
        should_create_for_area_callback=lambda area_id: (
            area_id not in created and area_id in areas_with_lights(hass)
        ),
        create_entities_callback=_create_entities_for_area,
    )
    for area_id in created:
        dynamic_manager.mark_area_tracked(area_id)
    await dynamic_manager.async_setup()


class DefaultBrightnessNumber(RestoreNumber):
    """Brightness (%) the area's lights turn on at when lighting turns them on."""

    _attr_has_entity_name = True
    _attr_translation_key = "turn_on_brightness"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:brightness-percent"
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = TURN_ON_BRIGHTNESS_MIN_PCT
    _attr_native_max_value = TURN_ON_BRIGHTNESS_MAX_PCT
    _attr_native_step = TURN_ON_BRIGHTNESS_STEP_PCT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        area_manager: AreaManager,
        area_id: str,
    ) -> None:
        """
        Initialize the setting of an area.

        Args:
            hass: Home Assistant instance
            entry: Config entry
            area_manager: AreaManager the rule engine reads the value from
            area_id: Area ID
        """
        self.hass = hass
        self._entry = entry
        self._area_manager = area_manager
        self._area_id = area_id

        area = ar.async_get(hass).async_get_area(area_id)
        area_name = area.name if area else area_id.replace("_", " ").title()

        self._attr_unique_id = f"{DOMAIN}_default_brightness_{area_id}"
        # Force an English entity_id from the first install: with a device name,
        # the pinned HA would derive it from the names, and the entity-id
        # migration of __init__.py would only rename it at the next restart
        self.entity_id = f"number.{DOMAIN}_default_brightness_{area_id}"
        self._attr_translation_placeholders = {"area_name": area_name}
        self._attr_device_info = get_area_device_info(  # type: ignore[assignment]
            entry.entry_id, area_id, area_name
        )
        self._attr_native_value = area_manager.get_turn_on_brightness(area_id)

    async def async_added_to_hass(self) -> None:
        """Restore the value chosen before the restart, if it is usable."""
        await super().async_added_to_hass()

        async_link_to_integration_device(
            self.hass,
            self._entry.entry_id,
            self.registry_entry.device_id if self.registry_entry else None,
        )

        last = await self.async_get_last_number_data()
        restored = last.native_value if last is not None else None
        self._attr_native_value = self._area_manager.set_turn_on_brightness(
            self._area_id, restored
        )
        if restored is not None and valid_turn_on_brightness(restored) is None:
            _LOGGER.warning(
                f"Turn-on brightness of {self._area_id}: restored value {restored} "
                f"unusable, back to {self._attr_native_value}%"
            )

    async def async_set_native_value(self, value: float) -> None:
        """Set the brightness the area's lights turn on at from now on."""
        self._attr_native_value = self._area_manager.set_turn_on_brightness(
            self._area_id, value
        )
        self.async_write_ha_state()
