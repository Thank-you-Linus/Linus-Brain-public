"""
Link a per-area Linus Brain device under the main integration device.

Home Assistant deprecated the `via_device` key of DeviceInfo (HA 2026.9, breaks
in 2027.8.0) in favour of `via_device_id`, which older versions do not accept.
The area DeviceInfo therefore carries no parent link at all; the link is set
here, through the device registry, with `async_update_device(via_device_id=...)`,
an API available and not deprecated on every supported version (since 2024.1.0).

Key responsibilities:
- Look up the main Linus Brain device of a config entry (identifiers
  `{(DOMAIN, entry_id)}`, see const.get_integration_device_info)
- Set the area device's `via_device_id` to it, only when it differs, so a
  restart writes nothing to the registry

Invariants:
- The main device exists before any platform is set up: async_setup_entry
  creates it explicitly before async_forward_entry_setups, and entities created
  later by DynamicEntityManager come after that point too
- A missing main device or a missing area device is a contract violation, not
  an expected state: HomeAssistantError is raised, never logged and skipped
"""

import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)


@callback
def async_link_to_integration_device(
    hass: HomeAssistant, entry_id: str, device_id: str | None
) -> None:
    """
    Make the device `device_id` a child of the entry's main Linus Brain device.

    Idempotent: the registry is only written when `via_device_id` is not
    already the main device's id.

    Args:
        hass: Home Assistant instance
        entry_id: Config entry ID owning both devices
        device_id: Device registry ID of the per-area device to link

    Raises:
        HomeAssistantError: the main device is missing from the registry for
            this entry, or `device_id` is None or unknown to the registry
    """
    device_reg = dr.async_get(hass)

    parent = device_reg.async_get_device(identifiers={(DOMAIN, entry_id)})
    if parent is None:
        raise HomeAssistantError(
            f"Linus Brain main device missing from the device registry for "
            f"config entry {entry_id}: it must be created by async_setup_entry "
            f"before any platform is set up"
        )

    if device_id is None:
        raise HomeAssistantError(
            f"Cannot link an area device of config entry {entry_id} to the main "
            f"Linus Brain device: the entity has no device in the registry"
        )

    device = device_reg.async_get(device_id)
    if device is None:
        raise HomeAssistantError(
            f"Cannot link device {device_id} of config entry {entry_id} to the "
            f"main Linus Brain device: device not found in the registry"
        )

    if device.via_device_id == parent.id:
        return

    device_reg.async_update_device(device_id, via_device_id=parent.id)
    _LOGGER.debug(
        f"Linked device {device.name} ({device_id}) to the main Linus Brain "
        f"device ({parent.id})"
    )
