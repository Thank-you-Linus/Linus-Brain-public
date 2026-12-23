"""
Config Flow for Linus Brain Integration

This module handles the UI-based configuration flow for setting up the Linus Brain
integration. Nothing is typed but the consent: the cloud destination is fixed by
the integration (const.SUPABASE_URL), and the only step is the versioned trust
contract. A reauth flow asks for that consent again when an entry lacks it.

Uniqueness: one entry per Home Assistant installation. The unique_id is the
installation id (homeassistant.helpers.instance_id, core.uuid; see
CONFIG_ENTRY_UNIQUE_ID_BASIS), read without any network request.
"""

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import instance_id as ha_instance_id
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONTRACT_ACCEPTED,
    CONF_CONTRACT_ACCEPTED_AT,
    CONF_CONTRACT_VERSION,
    CONF_DARK_LUX_THRESHOLD,
    CONF_ENVIRONMENTAL_CHECK_INTERVAL,
    CONF_INACTIVE_TIMEOUT,
    CONF_OCCUPIED_INACTIVE_TIMEOUT,
    CONF_OCCUPIED_THRESHOLD,
    CONF_PRESENCE_DETECTION_CONFIG,
    CONF_USE_SUN_ELEVATION,
    CONFIG_ENTRY_VERSION,
    CONTRACT_SITE,
    CONTRACT_VERSION,
    DEFAULT_DARK_THRESHOLD_LUX,
    DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL,
    DOMAIN,
    PRESENCE_DETECTION_OPTIONS,
)

_LOGGER = logging.getLogger(__name__)


def _build_options(user_input: dict[str, Any]) -> dict[str, Any]:
    """
    Build the config entry options, with defaults for the settings left empty.

    Args:
        user_input: Settings already chosen ({} at install: every default,
            each one adjustable afterwards in the options flow)

    Returns:
        Options dictionary
    """
    return {
        CONF_USE_SUN_ELEVATION: user_input.get(CONF_USE_SUN_ELEVATION, True),
        CONF_DARK_LUX_THRESHOLD: user_input.get(
            CONF_DARK_LUX_THRESHOLD, DEFAULT_DARK_THRESHOLD_LUX
        ),
        CONF_PRESENCE_DETECTION_CONFIG: user_input.get(
            CONF_PRESENCE_DETECTION_CONFIG,
            list(PRESENCE_DETECTION_OPTIONS.keys()),  # All enabled by default
        ),
        CONF_INACTIVE_TIMEOUT: user_input.get(CONF_INACTIVE_TIMEOUT, 60),
        CONF_OCCUPIED_THRESHOLD: user_input.get(CONF_OCCUPIED_THRESHOLD, 300),
        CONF_OCCUPIED_INACTIVE_TIMEOUT: user_input.get(
            CONF_OCCUPIED_INACTIVE_TIMEOUT, 300
        ),
        CONF_ENVIRONMENTAL_CHECK_INTERVAL: user_input.get(
            CONF_ENVIRONMENTAL_CHECK_INTERVAL, DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL
        ),
    }


class LinusBrainConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """
    Handle a config flow for Linus Brain.

    This class manages the step-by-step configuration process through the UI.
    """

    VERSION = CONFIG_ENTRY_VERSION

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return LinusBrainOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        """
        Handle the initial step of the config flow: no form, straight to consent.

        The entry is unique per Home Assistant installation; a second one for
        the same installation aborts with already_configured. No network.

        Args:
            user_input: Unused (the step shows no form)

        Returns:
            FlowResult of the consent step, or an abort
        """
        ha_id = await ha_instance_id.async_get(self.hass)
        await self.async_set_unique_id(ha_id)
        self._abort_if_unique_id_configured()
        return await self.async_step_consent()

    def _show_consent_form(self, step_id: str, errors: dict[str, str]) -> Any:
        """
        Show the trust contract form, shared by consent and reauth_confirm.

        Args:
            step_id: Step showing the form
            errors: Errors to display

        Returns:
            FlowResult showing the form
        """
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {vol.Required("accept_contract", default=False): bool}
            ),
            errors=errors,
            # Each translation adds its own page path to the site (see
            # CONTRACT_URL_FR/EN), so the link follows the user's language.
            description_placeholders={
                "contract_site": CONTRACT_SITE,
                "contract_version": CONTRACT_VERSION,
            },
        )

    async def async_step_consent(self, user_input: dict[str, Any] | None = None) -> Any:
        """
        Ask for the explicit acceptance of the versioned trust contract.

        The config entry is only created once the box is ticked, and stores the
        accepted version and the acceptance date in its data.

        Args:
            user_input: Dictionary containing the consent box, None on first display

        Returns:
            FlowResult showing the form again, or creating the entry
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get("accept_contract"):
                return self.async_create_entry(
                    title="Linus Brain",
                    data={
                        CONF_CONTRACT_ACCEPTED: True,
                        CONF_CONTRACT_VERSION: CONTRACT_VERSION,
                        CONF_CONTRACT_ACCEPTED_AT: dt_util.utcnow().isoformat(),
                    },
                    options=_build_options({}),
                )
            errors["base"] = "consent_required"

        return self._show_consent_form("consent", errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> Any:
        """
        Start the consent reauth of an entry without an accepted contract.

        Args:
            entry_data: Current data of the entry

        Returns:
            FlowResult of the reauth_confirm step
        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """
        Ask for the trust contract again, then reload the entry once.

        A loaded entry is reloaded by its own update listener when its data
        changes; only an entry without one (setup failed) is reloaded here.

        A consent date already present is never overwritten: the learning
        phase starts at the first acceptance.

        Args:
            user_input: Dictionary containing the consent box, None on first display

        Returns:
            FlowResult showing the form again, or aborting with
            reauth_successful
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get("accept_contract"):
                entry = self.hass.config_entries.async_get_entry(
                    self.context["entry_id"]
                )
                if entry is None:
                    return self.async_abort(reason="reauth_entry_missing")
                data = {
                    **entry.data,
                    CONF_CONTRACT_ACCEPTED: True,
                    CONF_CONTRACT_VERSION: CONTRACT_VERSION,
                }
                data.setdefault(CONF_CONTRACT_ACCEPTED_AT, dt_util.utcnow().isoformat())
                if entry.update_listeners:
                    # A loaded entry reloads itself from its update listener
                    # (async_reload_entry): reloading here as well would set
                    # it up twice (TK-929).
                    self.hass.config_entries.async_update_entry(entry, data=data)
                    return self.async_abort(reason="reauth_successful")
                return self.async_update_reload_and_abort(entry, data=data)
            errors["base"] = "consent_required"

        return self._show_consent_form("reauth_confirm", errors)

    async def async_step_import(self, import_config: dict[str, Any]) -> Any:
        """
        Refuse import from configuration.yaml.

        An installation cannot be created without the explicit consent of the
        user, which YAML cannot give.

        Args:
            import_config: Configuration from YAML

        Returns:
            FlowResult aborting the import
        """
        return self.async_abort(reason="import_not_supported")


class LinusBrainOptionsFlow(config_entries.OptionsFlow):
    """
    Handle options flow for Linus Brain.

    This allows users to modify configuration after initial setup.
    """

    # NOTE: No custom __init__ needed - config_entry is automatically available
    # from parent OptionsFlow class. Setting it manually is deprecated in HA 2025.12.

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        """
        Manage the options.

        Args:
            user_input: User input for options

        Returns:
            FlowResult for options
        """
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        # Get current option values
        current_use_sun = self.config_entry.options.get(CONF_USE_SUN_ELEVATION, True)
        current_dark_lux = self.config_entry.options.get(
            CONF_DARK_LUX_THRESHOLD, DEFAULT_DARK_THRESHOLD_LUX
        )
        current_inactive_timeout = self.config_entry.options.get(
            CONF_INACTIVE_TIMEOUT, 60
        )
        current_occupied_threshold = self.config_entry.options.get(
            CONF_OCCUPIED_THRESHOLD, 300
        )
        current_occupied_inactive_timeout = self.config_entry.options.get(
            CONF_OCCUPIED_INACTIVE_TIMEOUT, 300
        )
        current_environmental_check_interval = self.config_entry.options.get(
            CONF_ENVIRONMENTAL_CHECK_INTERVAL, DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL
        )
        current_presence_detection = self.config_entry.options.get(
            CONF_PRESENCE_DETECTION_CONFIG,
            list(PRESENCE_DETECTION_OPTIONS.keys()),  # All enabled by default
        )

        # Show options form
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_USE_SUN_ELEVATION,
                        default=current_use_sun,
                    ): bool,
                    vol.Optional(
                        CONF_DARK_LUX_THRESHOLD,
                        default=current_dark_lux,
                    ): vol.All(vol.Coerce(float), vol.Range(min=0, max=1000)),
                    vol.Optional(
                        CONF_PRESENCE_DETECTION_CONFIG,
                        default=current_presence_detection,
                    ): vol.All(
                        cv.multi_select(PRESENCE_DETECTION_OPTIONS),
                        vol.Length(min=1),
                    ),
                    vol.Optional(
                        CONF_INACTIVE_TIMEOUT,
                        default=current_inactive_timeout,
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=3600)),
                    vol.Optional(
                        CONF_OCCUPIED_THRESHOLD,
                        default=current_occupied_threshold,
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=7200)),
                    vol.Optional(
                        CONF_OCCUPIED_INACTIVE_TIMEOUT,
                        default=current_occupied_inactive_timeout,
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=7200)),
                    vol.Optional(
                        CONF_ENVIRONMENTAL_CHECK_INTERVAL,
                        default=current_environmental_check_interval,
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=600)),
                }
            ),
            description_placeholders={
                "use_sun_elevation_desc": (
                    "When enabled, area darkness is determined by BOTH illuminance "
                    "and sun elevation (dark if lux < 20 OR sun < 3°). "
                    "When disabled, ONLY illuminance is used (dark if lux < 20). "
                    "Disable this to test illuminance-based automation during nighttime."
                ),
                "dark_lux_threshold_desc": (
                    "Lux level below which an area with an illuminance sensor is "
                    "considered dark; automatic lighting uses this value. "
                    "Default: 20 lux. Range: 0-1000 lux."
                ),
                "presence_detection_config_desc": (
                    "Select which sensor types should trigger presence detection. "
                    "Motion sensors are recommended for most setups. "
                    "Media players can detect presence when watching TV/movies. "
                    "At least one option must be selected."
                ),
                "inactive_timeout_desc": (
                    "Timeout in seconds after 'movement' stops before area becomes 'inactive'. "
                    "Default: 60 seconds. Range: 1-3600 seconds."
                ),
                "occupied_threshold_desc": (
                    "Duration in seconds of continuous movement before area transitions from 'movement' to 'occupied'. "
                    "Default: 300 seconds (5 min). Range: 1-7200 seconds."
                ),
                "occupied_inactive_timeout_desc": (
                    "Timeout in seconds after 'occupied' stops before area becomes 'inactive'. "
                    "Should typically be longer than movement timeout to avoid rapid transitions. "
                    "Default: 300 seconds (5 min). Range: 1-7200 seconds."
                ),
                "environmental_check_interval_desc": (
                    "Minimum time in seconds between two times the lights turn on because the area got dark. "
                    "Turning them off for brightness does not use it: it waits its own delay (5 minutes by default, set in the cloud). "
                    "Default: 30 seconds. Range: 5-600 seconds."
                ),
            },
        )
