"""
Number platform for Linus Brain.

Provides the per-area brightness of the automatic turn-on
(number.linus_brain_default_brightness_{area}, issue public#5).

Key responsibilities:
- Create one setting per area with a light, the areas that get the
  automatic_lighting switch, at startup and as new lights appear
  (DynamicEntityManager)
- Show the brightness applied in the area and where it comes from (attribute
  turn_on_brightness_source: user, learned or default; attribute
  learned_turn_on_brightness): the household's value always wins, else the
  value the cloud learned from the manual adjustments (TK-994, last known
  value kept offline), else DEFAULT_TURN_ON_BRIGHTNESS_PCT. The app synced
  from the cloud never changes it
- Restore both values after a restart (extra restore data, no .storage file of
  its own) and hand them to the AreaManager, which the rule engine reads when
  lighting turns the area's lights on. A value stored before TK-994 (no
  user_value) is kept as the household's, 100 included: an area set up before
  learning keeps its value until the household hands it back
- Follow SIGNAL_TURN_ON_BRIGHTNESS_UPDATED (a new learned value) and offer the
  entity service linus_brain.use_learned_turn_on_brightness, which forgets the
  household's value so the learned one (or 100 %) applies
"""

import dataclasses
import logging
from typing import Any

from homeassistant.components.number import (
    NumberExtraStoredData,
    NumberMode,
    RestoreNumber,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (  # type: ignore[attr-defined]
    DOMAIN,
    SIGNAL_TURN_ON_BRIGHTNESS_UPDATED,
    TURN_ON_BRIGHTNESS_MAX_PCT,
    TURN_ON_BRIGHTNESS_MIN_PCT,
    TURN_ON_BRIGHTNESS_STEP_PCT,
    get_area_device_info,
)
from .utils.area_manager import AreaManager, valid_turn_on_brightness
from .utils.device_link import async_link_to_integration_device

_LOGGER = logging.getLogger(__name__)

LIGHT_DOMAIN = "light"

# Entity service that hands an area back to the learned value (TK-994)
SERVICE_USE_LEARNED_TURN_ON_BRIGHTNESS = "use_learned_turn_on_brightness"
ATTR_TURN_ON_BRIGHTNESS_SOURCE = "turn_on_brightness_source"
ATTR_LEARNED_TURN_ON_BRIGHTNESS = "learned_turn_on_brightness"


@dataclasses.dataclass
class TurnOnBrightnessExtraStoredData(NumberExtraStoredData):
    """Restore data of the setting: the household's value and the learned one.

    Its user_value key (even null) marks the TK-994 format; data stored
    before it holds native_value only.
    """

    user_value: int | None = None
    learned_value: int | None = None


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

    entry_data = hass.data[DOMAIN][entry.entry_id]
    area_manager: AreaManager = entry_data["area_manager"]
    learned_brightness = entry_data.get("learned_brightness")
    created: set[str] = set()

    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_USE_LEARNED_TURN_ON_BRIGHTNESS,
        {},
        "async_use_learned_turn_on_brightness",
    )

    def _create_entities_for_area(
        area_id: str, area_name: str | None = None
    ) -> list[Any]:
        if area_id in created:
            return []
        created.add(area_id)
        return [
            DefaultBrightnessNumber(
                hass, entry, area_manager, area_id, learned_brightness
            )
        ]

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
        learned_brightness: Any = None,
    ) -> None:
        """
        Initialize the setting of an area.

        Args:
            hass: Home Assistant instance
            entry: Config entry
            area_manager: AreaManager the rule engine reads the value from
            area_id: Area ID
            learned_brightness: LearnedTurnOnBrightness, which applies a
                learned value restored after a restart (TK-994)
        """
        self.hass = hass
        self._entry = entry
        self._area_manager = area_manager
        self._area_id = area_id
        self._learned_brightness = learned_brightness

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
        self._source = "default"
        self._learned: int | None = None
        self._refresh_applied()

    def _refresh_applied(self) -> bool:
        """Read the applied value, its source and the learned value; True if changed."""
        value, source = self._area_manager.get_turn_on_brightness_with_source(
            self._area_id
        )
        learned = self._area_manager.get_learned_turn_on_brightness(self._area_id)
        changed = (self._attr_native_value, self._source, self._learned) != (
            value,
            source,
            learned,
        )
        self._attr_native_value = value
        self._source = source
        self._learned = learned
        return changed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Where the applied value comes from, and the learned value (or None)."""
        return {
            ATTR_TURN_ON_BRIGHTNESS_SOURCE: self._source,
            ATTR_LEARNED_TURN_ON_BRIGHTNESS: self._learned,
        }

    @property
    def extra_restore_state_data(self) -> TurnOnBrightnessExtraStoredData:
        """The number data plus the household's value and the learned one."""
        value, source = self._area_manager.get_turn_on_brightness_with_source(
            self._area_id
        )
        return TurnOnBrightnessExtraStoredData(
            self.native_max_value,
            self.native_min_value,
            self.native_step,
            self.native_unit_of_measurement,
            self.native_value,
            user_value=value if source == "user" else None,
            learned_value=self._area_manager.get_learned_turn_on_brightness(
                self._area_id
            ),
        )

    async def async_added_to_hass(self) -> None:
        """Restore the values kept before the restart, if they are usable."""
        await super().async_added_to_hass()

        async_link_to_integration_device(
            self.hass,
            self._entry.entry_id,
            self.registry_entry.device_id if self.registry_entry else None,
        )

        last = await self.async_get_last_extra_data()
        stored = last.as_dict() if last is not None else None
        if isinstance(stored, dict) and "user_value" in stored:
            restored = stored.get("user_value")
            learned = stored.get("learned_value")
        else:
            # Stored before TK-994: native_value cannot tell a default from a
            # 100 % chosen on purpose, so any usable value stays the
            # household's (it keeps the hand)
            restored = stored.get("native_value") if isinstance(stored, dict) else None
            learned = None
        self._area_manager.set_turn_on_brightness(self._area_id, restored)
        if self._learned_brightness is not None:
            self._learned_brightness.restore(self._area_id, learned)
        self._refresh_applied()
        if restored is not None and valid_turn_on_brightness(restored) is None:
            _LOGGER.warning(
                f"Turn-on brightness of {self._area_id}: restored value {restored} "
                f"unusable, back to {self._attr_native_value}%"
            )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_TURN_ON_BRIGHTNESS_UPDATED,
                self._async_learned_updated,
            )
        )

    @callback
    def _async_learned_updated(self) -> None:
        """A new learned value arrived: show the applied value again if it changed."""
        if self._refresh_applied():
            self.async_write_ha_state()

    async def async_set_native_value(self, value: float) -> None:
        """Set the household's brightness the area's lights turn on at from now on."""
        self._area_manager.set_turn_on_brightness(self._area_id, value)
        self._refresh_applied()
        self.async_write_ha_state()

    async def async_use_learned_turn_on_brightness(self) -> None:
        """Forget the household's value: the learned brightness, or 100 %, applies."""
        self._area_manager.clear_turn_on_brightness(self._area_id)
        self._refresh_applied()
        self.async_write_ha_state()
