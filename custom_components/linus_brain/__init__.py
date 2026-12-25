"""
Linus Brain - Home Assistant Custom Integration

This component serves as an AI bridge between Home Assistant and a cloud brain (Supabase).
It learns presence patterns per area by collecting local signals and can later return
automation rules based on AI analysis.

Main responsibilities:
- Initialize the integration (cloud destination fixed by the integration)
- Migrate config entries v1 (typed Supabase URL and key) to v2, then 2.1 to
  2.2 (consent per data category, TK-996)
- Set up the data coordinator for state management
- Register event listeners for entity state changes
- Load diagnostic sensor platforms
- Manage integration lifecycle (setup/unload)
"""

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import instance_id as ha_instance_id

if TYPE_CHECKING:
    from homeassistant.helpers.entity_registry import RegistryEntry

from .const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONSENT_WITHDRAWN_AT,
    CONF_CONTRACT_ACCEPTED,
    CONF_SUPABASE_URL,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    CONSENT_MANUAL_ACTIONS,
    DOMAIN,
    IDENTITY_BLOCKING_STATES,
    LEGACY_CREDENTIAL_KEYS,
    RECOVERY_PROBE_INTERVAL,
    SUPABASE_URL,
    get_integration_device_info,
)
from .coordinator import LinusBrainCoordinator
from .services import async_setup_services, async_unload_services
from .utils.cloud_recovery import CloudRecoveryManager
from .utils.consent import category_accepted, category_withdrawn_at
from .utils.event_listener import EventListener
from .utils.insights_manager import InsightsManager
from .utils.learned_brightness import LearnedTurnOnBrightness
from .utils.learning_phase import async_setup_learning_phase
from .utils.light_jump import LightJumpStore, build_meter
from .utils.light_learning import LightLearning
from .utils.rule_engine import RuleEngine

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]

# Categories an entry consented before TK-996 (one box for the whole contract)
# is read as having accepted. FROZEN: never read from the live registry
# (const.CONSENT_CATEGORIES_REFUSABLE), so a category added later (energy, for
# instance) stays absent, hence refused, until the home accepts it. The
# measured brightness rise, also announced by contract v1, is no longer sent
# since TK-990 (margin learned locally): it is not a category any more.
BETA_CONSENT_CATEGORIES = ("manual_actions",)

# hass.data[DOMAIN][entry_id] key of what a change of the entry must reload
RELOAD_SIGNATURE_KEY = "reload_signature"


async def async_migrate_device_areas(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Migrate Linus Brain devices to their correct areas.

    This function ensures that area-specific Linus Brain devices are assigned
    to their corresponding Home Assistant areas via the device registry.

    This is necessary because we removed 'suggested_area' from device_info
    to prevent creating duplicate areas when area_id is a hash.

    Instead, we directly assign devices to areas using the device_registry API.

    This migration is safe to run multiple times - it will only update devices
    that need updating.

    Args:
        hass: Home Assistant instance
        entry: Config entry for this integration
    """
    from homeassistant.helpers import device_registry as dr

    device_reg = dr.async_get(hass)
    area_reg = area_registry.async_get(hass)

    # Get all devices for this integration
    devices = dr.async_entries_for_config_entry(device_reg, entry.entry_id)

    if not devices:
        _LOGGER.debug("No devices found for area migration")
        return

    migrations_needed = []

    for device in devices:
        # Skip the main integration device (no area assignment needed)
        for identifier in device.identifiers:
            if identifier[0] == DOMAIN and identifier[1] == entry.entry_id:
                # This is the main integration device
                continue

            # Check if this is an area-specific device
            # Format: (DOMAIN, f"{entry_id}_{area_id}")
            if identifier[0] == DOMAIN and "_" in identifier[1]:
                # Extract area_id from identifier
                identifier_str = identifier[1]
                if identifier_str.startswith(f"{entry.entry_id}_"):
                    area_id = identifier_str.replace(f"{entry.entry_id}_", "")

                    # Verify this area exists in Home Assistant
                    area = area_reg.async_get_area(area_id)
                    if not area:
                        _LOGGER.warning(
                            f"Device {device.name} references non-existent area: {area_id}"
                        )
                        continue

                    # Check if device needs migration
                    if device.area_id != area_id:
                        migrations_needed.append(
                            {
                                "device": device,
                                "current_area": device.area_id,
                                "target_area": area_id,
                                "area_name": area.name,
                            }
                        )

    if not migrations_needed:
        _LOGGER.info("Device area migration check: All devices correctly assigned ✓")
        return

    # Perform migrations
    _LOGGER.info(
        f"Device area migration: Found {len(migrations_needed)} devices to migrate"
    )

    migrated_count = 0
    for migration in migrations_needed:
        device_entry = migration["device"]
        target_area_id = migration["target_area"]
        area_name = migration["area_name"]

        # Type assertions: validate types from migration dict
        assert isinstance(target_area_id, str)
        if not hasattr(device_entry, "id"):
            _LOGGER.error(f"Invalid device entry in migration: {device_entry}")
            continue

        try:
            # Update device area using device_registry
            device_reg.async_update_device(device_entry.id, area_id=target_area_id)  # type: ignore[union-attr]

            _LOGGER.info(
                f"Migrated device '{device_entry.name}' to area '{area_name}' ({target_area_id})"  # type: ignore[union-attr]
            )
            migrated_count += 1

        except Exception as err:
            _LOGGER.error(
                f"Failed to migrate device '{device_entry.name}' to area '{area_name}': {err}"  # type: ignore[union-attr]
            )

    if migrated_count > 0:
        _LOGGER.info(
            f"Device area migration complete: {migrated_count} devices assigned to areas"
        )
    else:
        _LOGGER.warning("Device area migration complete: No devices could be migrated")


async def async_migrate_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Migrate entity IDs from localized names to English.

    This function automatically renames entities that were created with localized
    entity_ids (e.g., French) to their proper English equivalents.

    This migration is safe to run multiple times - it will only rename entities
    that need renaming.

    Args:
        hass: Home Assistant instance
        entry: Config entry for this integration
    """
    entity_reg = er.async_get(hass)

    # Get all entities for this integration
    entities = er.async_entries_for_config_entry(entity_reg, entry.entry_id)

    if not entities:
        _LOGGER.debug("No entities found for migration check")
        return

    # Define the mapping from translation_key to expected English entity_id suffix
    # These are the patterns we expect for properly named entities
    EXPECTED_ENTITY_IDS = {
        # Button entities
        "sync": "sync",
        # Sensor entities (global)
        "last_sync": "last_sync",
        "monitored_areas": "monitored_areas",
        "errors": "errors",
        "cloud_health": "cloud_health",
        "rule_engine": "rule_engine",
        "activities": "activities",
        # Sensor entities (per-area activity sensors use pattern: activity_{area_id})
        "activity": "activity",
        # Sensor entities (per-app sensors use pattern: app_{app_id})
        "app": "app",
        # Sensor entities (per-area insight sensors use pattern: {insight_type}_{area_id})
        "dark_threshold": "dark_threshold",
        "bright_threshold": "bright_threshold",
        "default_brightness": "default_brightness",
        # Switch entities (per-area feature switches use pattern: feature_{feature_id}_{area_id})
        "feature_automatic_lighting": "feature_automatic_lighting",
    }

    migrations_needed = []

    for entity_entry in entities:
        # Skip entities without translation_key
        if not entity_entry.translation_key:
            continue

        current_entity_id = entity_entry.entity_id
        platform, _current_name = current_entity_id.split(".", 1)

        # Determine expected entity_id based on translation_key
        translation_key = entity_entry.translation_key

        # Handle different entity types
        if translation_key == "activity":
            # Activity sensors: sensor.linus_brain_activity_{area_id}
            # Extract area_id from unique_id which is: linus_brain_activity_{area_id}
            if entity_entry.unique_id and entity_entry.unique_id.startswith(
                "linus_brain_activity_"
            ):
                area_id = entity_entry.unique_id.replace("linus_brain_activity_", "")
                expected_name = f"linus_brain_activity_{area_id}"
            else:
                continue

        elif translation_key in [
            "dark_threshold",
            "bright_threshold",
            "default_brightness",
        ]:
            # Insight sensors: sensor.linus_brain_{insight_type}_{area_id}
            # Extract area_id from unique_id which is: linus_brain_insight_{insight_type}_{area_id}
            if entity_entry.unique_id and entity_entry.unique_id.startswith(
                "linus_brain_insight_"
            ):
                # unique_id format: linus_brain_insight_{insight_type}_{area_id}
                parts = entity_entry.unique_id.split(
                    "_", 3
                )  # Split into ["linus", "brain", "insight", "{type}_{area}"]
                if len(parts) >= 4:
                    # parts[3] is "{insight_type}_{area_id}"
                    type_and_area = parts[3]
                    # Find the insight type
                    for insight_type in [
                        "dark_threshold",
                        "bright_threshold",
                        "default_brightness",
                    ]:
                        if type_and_area.startswith(insight_type + "_"):
                            area_id = type_and_area.replace(insight_type + "_", "")
                            expected_name = f"linus_brain_{insight_type}_{area_id}"
                            break
                    else:
                        continue
                else:
                    continue
            else:
                continue

        elif translation_key == "app":
            # App sensors: sensor.linus_brain_app_{app_id}
            # Extract app_id from unique_id which is: linus_brain_app_{app_id}
            if entity_entry.unique_id and entity_entry.unique_id.startswith(
                "linus_brain_app_"
            ):
                app_id = entity_entry.unique_id.replace("linus_brain_app_", "")
                expected_name = f"linus_brain_app_{app_id}"
            else:
                continue

        elif translation_key.startswith("feature_"):
            # Feature switches: switch.linus_brain_feature_{feature_id}_{area_id}
            # Extract from unique_id which is: linus_brain_feature_{feature_id}_{area_id}
            if entity_entry.unique_id and entity_entry.unique_id.startswith(
                "linus_brain_feature_"
            ):
                suffix = entity_entry.unique_id.replace("linus_brain_", "")
                expected_name = f"linus_brain_{suffix}"
            else:
                continue

        elif translation_key == "turn_on_brightness":
            # Turn-on brightness settings: number.linus_brain_default_brightness_{area_id}
            # The unique_id is the expected name: linus_brain_default_brightness_{area_id}
            if entity_entry.unique_id and entity_entry.unique_id.startswith(
                "linus_brain_default_brightness_"
            ):
                expected_name = entity_entry.unique_id
            else:
                continue

        elif translation_key in EXPECTED_ENTITY_IDS:
            # Standard entities: use direct mapping
            expected_name = f"linus_brain_{EXPECTED_ENTITY_IDS[translation_key]}"
        else:
            # Unknown translation_key, skip
            continue

        expected_entity_id = f"{platform}.{expected_name}"

        # Check if migration is needed
        if current_entity_id != expected_entity_id:
            migrations_needed.append(
                {
                    "entity_entry": entity_entry,
                    "current": current_entity_id,
                    "expected": expected_entity_id,
                    "translation_key": translation_key,
                }
            )

    if not migrations_needed:
        _LOGGER.info(
            "Entity ID migration check: All entities already have English entity_ids ✓"
        )
        return

    # Perform migrations
    _LOGGER.info(
        f"Entity ID migration: Found {len(migrations_needed)} entities to migrate"
    )

    migrated_count = 0
    for migration in migrations_needed:
        entity_reg_entry: RegistryEntry = migration["entity_entry"]  # type: ignore[assignment]
        current_id: str = migration["current"]  # type: ignore[assignment]
        expected_id: str = migration["expected"]  # type: ignore[assignment]

        try:
            # Check if target entity_id already exists
            if entity_reg.async_get(expected_id):
                _LOGGER.warning(
                    f"Cannot migrate {current_id} → {expected_id}: Target entity_id already exists"
                )
                continue

            # Perform the migration
            entity_reg.async_update_entity(
                entity_reg_entry.entity_id, new_entity_id=expected_id
            )

            _LOGGER.info(f"Migrated: {current_id} → {expected_id}")
            migrated_count += 1

        except Exception as err:
            _LOGGER.error(f"Failed to migrate {current_id} → {expected_id}: {err}")

    if migrated_count > 0:
        _LOGGER.info(
            f"Entity ID migration complete: {migrated_count} entities renamed to English"
        )
    else:
        _LOGGER.warning("Entity ID migration complete: No entities could be migrated")


async def async_cleanup_orphaned_group_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """
    Remove leftover binary_sensor.linus_brain_presence_detection_*/
    light.linus_brain_all_lights_* entity_registry entries from installs
    predating their removal (superseded by Linus Dashboard's own native
    presence/light-group entities — see that integration's PR for the
    rationale). PLATFORMS no longer includes BINARY_SENSOR/LIGHT, so these
    entities never get recreated and would otherwise sit in the registry
    forever as permanently "unavailable".
    """
    entity_reg = er.async_get(hass)
    orphaned = [
        entity_entry.entity_id
        for entity_entry in list(entity_reg.entities.values())
        if entity_entry.config_entry_id == entry.entry_id
        and entity_entry.unique_id
        and (
            entity_entry.unique_id.startswith("linus_brain_presence_detection_")
            or entity_entry.unique_id.startswith("linus_brain_all_lights_")
        )
    ]
    for entity_id in orphaned:
        entity_reg.async_remove(entity_id)
        _LOGGER.info("Removed orphaned group entity: %s", entity_id)


def _typed_url_is_foreign(data: Mapping[str, Any]) -> bool:
    """Tell whether a v1 entry's typed address is not the Linus cloud."""
    typed = data.get(CONF_SUPABASE_URL) or data.get(CONF_URL)
    if not isinstance(typed, str) or not typed.strip():
        return False
    return typed.strip().rstrip("/").lower() != SUPABASE_URL.rstrip("/").lower()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """
    Migrate a config entry to the current version, without any network.

    v1 -> v2 (TK-194): the typed Supabase URL and key are dropped, the
    unique_id becomes the Home Assistant installation id (uniqueness basis:
    CONFIG_ENTRY_UNIQUE_ID_BASIS). Everything else is copied as is, including
    the trust contract consent and its date (CONF_CONTRACT_ACCEPTED_AT is
    never rewritten). Options, entry_id, entities and devices are untouched.
    One exception: an entry whose typed address was not the Linus cloud
    keeps its date but loses the consent (it covered the Linus cloud only),
    so nothing goes to the Linus cloud before it is accepted again.

    2.1 -> 2.2 (TK-996): the consent per data category is added. An entry
    whose contract is accepted gets every category of BETA_CONSENT_CATEGORIES
    (frozen list), an entry without it gets none. The contract consent, its
    version and its date are copied as is; no reauth is asked.

    Args:
        hass: Home Assistant instance
        entry: Config entry to migrate

    Returns:
        True when the entry is at the current version, False when it cannot
        be migrated (another entry already holds this installation): the
        entry then stays in v1, intact and not loaded
    """
    if entry.version > CONFIG_ENTRY_VERSION:
        # Downgrade from a future version: refuse rather than guess.
        return False

    if entry.version == 1:
        ha_id = await ha_instance_id.async_get(hass)
        for other in hass.config_entries.async_entries(DOMAIN):
            if other.entry_id != entry.entry_id and other.unique_id == ha_id:
                _LOGGER.warning(
                    f"Linus Brain entry {entry.title} not migrated: another entry "
                    "is already configured for this Home Assistant installation"
                )
                return False

        data = {
            key: value
            for key, value in entry.data.items()
            if key not in LEGACY_CREDENTIAL_KEYS
        }
        if _typed_url_is_foreign(entry.data) and data.get(CONF_CONTRACT_ACCEPTED):
            # The consent covered the Linus cloud only, not an address the home
            # typed itself: data now going to the Linus cloud needs it again
            # (reauth; the first acceptance date is kept).
            data[CONF_CONTRACT_ACCEPTED] = False
            _LOGGER.warning(
                f"Linus Brain entry {entry.title} sent its data to its own "
                "Supabase address: the trust contract of the Linus cloud must "
                "be accepted before anything is sent there"
            )
        hass.config_entries.async_update_entry(
            entry, data=data, unique_id=ha_id, version=CONFIG_ENTRY_VERSION
        )
        _LOGGER.info("Linus Brain entry migrated to version 2 (no URL nor key)")

    if (
        entry.version == CONFIG_ENTRY_VERSION
        and entry.minor_version < CONFIG_ENTRY_MINOR_VERSION
    ):
        data = dict(entry.data)
        data[CONF_CONSENT_CATEGORIES] = (
            dict.fromkeys(BETA_CONSENT_CATEGORIES, True)
            if data.get(CONF_CONTRACT_ACCEPTED) is True
            else {}
        )
        hass.config_entries.async_update_entry(
            entry, data=data, minor_version=CONFIG_ENTRY_MINOR_VERSION
        )
        _LOGGER.info(
            "Linus Brain entry migrated to version 2.2 (consent per data category)"
        )

    return True


def _reload_signature(entry: ConfigEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    What a change of the entry must reload: everything but the categories.

    Args:
        entry: Config entry

    Returns:
        (options, data without CONF_CONSENT_CATEGORIES nor
        CONF_CONSENT_WITHDRAWN_AT)
    """
    return (
        dict(entry.options),
        {
            key: value
            for key, value in entry.data.items()
            if key not in (CONF_CONSENT_CATEGORIES, CONF_CONSENT_WITHDRAWN_AT)
        },
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """
    Set up Linus Brain from a config entry.

    This function is called when the user has configured the integration via the UI.
    It initializes the coordinator, event listener, and loads platforms.

    Args:
        hass: Home Assistant instance
        entry: Config entry (trust contract consent and user options)

    Returns:
        True if setup was successful, False otherwise
    """
    _LOGGER.info("Setting up Linus Brain integration")

    # Learning phase reminder: synchronous, before any cloud I/O, so it neither
    # delays the setup nor depends on the database being reachable
    async_setup_learning_phase(hass, entry)

    # Consent barrier: without an accepted trust contract nothing goes to the
    # cloud. The client is built disabled (no I/O at all), no identity is
    # requested, and the consent is asked again through a reauth flow; the
    # lighting keeps running on the local cache.
    consent_given = entry.data.get(CONF_CONTRACT_ACCEPTED) is True

    # Initialize the data coordinator
    # This manages periodic updates and state aggregation
    coordinator = LinusBrainCoordinator(
        hass=hass,
        config_entry=entry,
        cloud_enabled=consent_given,
    )

    instance_id = None
    if not consent_given:
        _LOGGER.warning(
            "Trust contract not accepted: nothing is sent to the cloud until it is"
        )
        entry.async_start_reauth(hass)
    else:
        # Initialize app storage with cloud sync BEFORE first refresh, so
        # ActivityTracker has activities available when it initializes. The
        # cloud may be unreachable or refuse the identity: setup must still
        # complete with an unknown instance_id rather than failing to load.
        try:
            instance_id = await coordinator.get_or_create_instance_id()
        except Exception as err:
            # A refusal was already reported once, by the coordinator
            log = (
                _LOGGER.debug
                if coordinator.identity_state in IDENTITY_BLOCKING_STATES
                else _LOGGER.warning
            )
            log(f"Instance identity unavailable, continuing without it: {err}")

    area_ids = [area.id for area in area_registry.async_get(hass).async_list_areas()]

    _LOGGER.info(
        f"Initializing app storage for instance {instance_id or 'unknown'} "
        f"with {len(area_ids)} areas"
    )
    await coordinator.app_storage.async_initialize(
        coordinator.supabase_client, instance_id, area_ids
    )

    # Apply user configuration overrides to activity timeouts
    from .const import (
        CONF_ENVIRONMENTAL_CHECK_INTERVAL,
        CONF_INACTIVE_TIMEOUT,
        CONF_OCCUPIED_INACTIVE_TIMEOUT,
        CONF_OCCUPIED_THRESHOLD,
        DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL,
    )

    inactive_timeout = entry.options.get(CONF_INACTIVE_TIMEOUT)
    occupied_threshold = entry.options.get(CONF_OCCUPIED_THRESHOLD)
    occupied_inactive_timeout = entry.options.get(CONF_OCCUPIED_INACTIVE_TIMEOUT)
    environmental_check_interval = entry.options.get(
        CONF_ENVIRONMENTAL_CHECK_INTERVAL, DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL
    )
    await coordinator.app_storage.apply_config_overrides_async(
        inactive_timeout=inactive_timeout,
        occupied_threshold=occupied_threshold,
        occupied_inactive_timeout=occupied_inactive_timeout,
        environmental_check_interval=environmental_check_interval,
    )

    # Initialize insights manager and load insights from Supabase
    insights_manager = InsightsManager(coordinator.supabase_client)
    await insights_manager.async_setup_store(hass)
    await insights_manager.async_load(instance_id)
    _LOGGER.info(f"Loaded {len(insights_manager._cache)} insights from Supabase")

    # Pass insights_manager to area_manager for cloud insights (shared values)
    coordinator.area_manager._insights_manager = insights_manager

    # DON'T do the first refresh here - wait until after platforms are loaded
    # This prevents race conditions where entities try to access coordinator.data before it exists
    _LOGGER.debug(
        "Deferring first coordinator refresh until after platforms are loaded. "
        "coordinator.data is: %s",
        (
            "None"
            if coordinator.data is None
            else f"dict with {len(coordinator.data)} keys"
        ),
    )

    await coordinator.light_action_buffer.async_load()
    # A refused category: an action buffered before the refusal never leaves,
    # even when an earlier purge could not be saved and the category was
    # accepted again since (its withdrawal mark is persisted with the entry)
    if not category_accepted(entry, CONSENT_MANUAL_ACTIONS):
        await coordinator.light_action_buffer.async_purge()
    else:
        await coordinator.light_action_buffer.async_drop_queued_before(
            category_withdrawn_at(entry, CONSENT_MANUAL_ACTIONS)
        )
    light_learning = LightLearning(hass, coordinator)

    # Turn-on brightness learned per area by the cloud (TK-994): read only
    # with the trust contract accepted and an instance known
    learned_brightness = LearnedTurnOnBrightness(
        hass, coordinator, coordinator.area_manager, consent_given
    )

    # Cloud recovery manager: sole owner of the degraded -> nominal transition
    cloud_recovery = CloudRecoveryManager(
        hass, coordinator, insights_manager, light_learning, learned_brightness
    )
    coordinator.cloud_recovery = cloud_recovery

    _LOGGER.info("🎧 Creating EventListener...")
    event_listener = EventListener(hass, coordinator, light_learning)

    _LOGGER.info("🎧 Starting EventListener...")
    await event_listener.async_start_listening()
    _LOGGER.info("🎧 EventListener started successfully!")
    entry.async_on_unload(event_listener.async_stop_listening)

    async def async_check_activity_timeouts(_now=None):
        """Check and update activity states based on timeouts."""
        # Check activity states for all areas (activity tracking is always active)
        for area_id in coordinator.activity_tracker._area_states:
            await coordinator.activity_tracker.async_evaluate_activity(area_id)
        coordinator.async_update_listeners()

    from datetime import timedelta

    from homeassistant.helpers.event import async_track_time_interval

    timeout_checker = async_track_time_interval(
        hass, async_check_activity_timeouts, timedelta(seconds=30)
    )
    entry.async_on_unload(timeout_checker)

    async def async_refresh_remote_config(_now=None):
        """
        Probe cloud availability and restore nominal mode when it comes back.

        All the recovery logic lives in CloudRecoveryManager, which owns the
        availability latch and runs the ordered recovery sequence exactly once
        per unavailable -> available edge.
        """
        await coordinator.cloud_recovery.async_probe()

    # Probe cloud availability to detect the return to nominal mode
    remote_config_refresher = async_track_time_interval(
        hass, async_refresh_remote_config, timedelta(seconds=RECOVERY_PROBE_INTERVAL)
    )
    entry.async_on_unload(remote_config_refresher)

    rule_engine = RuleEngine(
        hass,
        entry.entry_id,
        coordinator.activity_tracker,
        coordinator.app_storage,
        coordinator.area_manager,
        coordinator.feature_flag_manager,
    )
    await rule_engine.async_initialize()
    entry.async_on_unload(rule_engine.async_shutdown)

    # Link rule_engine to coordinator for activity-triggered evaluations
    coordinator.rule_engine = rule_engine

    # Brightness margin learned per area (issue #50, step 2, TK-956), locally
    # (TK-990): the meter measures the lux jump of Linus Brain's own turn-ons
    # (its Context), the store keeps the jumps in Home Assistant and computes
    # the area's margin, and the area manager applies it. Nothing of it goes to
    # the cloud, so it runs with or without the trust contract accepted.
    light_jump_store = LightJumpStore(hass)
    await light_jump_store.async_load()
    light_jump_meter = build_meter(
        hass,
        coordinator.area_manager,
        rule_engine.action_executor.own_command_id,
        light_jump_store.add,
    )
    event_listener.light_jump_meter = light_jump_meter
    entry.async_on_unload(light_jump_meter.shutdown)
    coordinator.area_manager.learned_margin = light_jump_store.margin

    # Link coordinator to activity_tracker for timeout-triggered updates
    coordinator.activity_tracker.coordinator = coordinator

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "event_listener": event_listener,
        "light_learning": light_learning,
        "rule_engine": rule_engine,
        "area_manager": coordinator.area_manager,
        "activity_tracker": coordinator.activity_tracker,
        "insights_manager": insights_manager,
        "cloud_recovery": cloud_recovery,
        "learned_brightness": learned_brightness,
        RELOAD_SIGNATURE_KEY: _reload_signature(entry),
    }

    # Register services (only once, not per config entry)
    if len(hass.data[DOMAIN]) == 1:
        await async_setup_services(hass)
        entry.async_on_unload(lambda: async_unload_services(hass))

    # Migrate entity IDs from localized names to English (if needed)
    # This runs before platforms are loaded, so it renames existing entities
    # before new ones are created
    await async_migrate_entity_ids(hass, entry)

    # Migrate devices to their correct areas (if needed)
    # This ensures area-specific devices are assigned to the right areas
    # without using suggested_area (which causes duplicate areas with hash IDs)
    await async_migrate_device_areas(hass, entry)

    # Clean up presence/light-group entities orphaned by their removal
    # (superseded by Linus Dashboard's own native equivalents)
    await async_cleanup_orphaned_group_entities(hass, entry)

    # Create the main Linus Brain device explicitly, before any platform.
    # Invariant: the parent device exists before any area entity is added, at
    # setup or later through DynamicEntityManager, because each area entity
    # links its device to it (utils.device_link, which raises if it is missing).
    # Same identifiers as the global sensors: an existing device is returned
    # as is, no duplicate.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **get_integration_device_info(entry.entry_id),
    )

    # Forward the setup to sensor platform
    _LOGGER.debug("Loading platforms: %s", PLATFORMS)
    _LOGGER.debug(
        "coordinator.data before platform load: %s",
        (
            "None"
            if coordinator.data is None
            else f"dict with {len(coordinator.data)} keys"
        ),
    )
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _LOGGER.debug("All platforms loaded successfully")
    except Exception as err:
        _LOGGER.exception(f"Failed to load platforms: {err}")
        raise

    # Learned turn-on brightness (TK-994): first read once the number entities
    # exist (they apply it through the signal), then every hour
    await learned_brightness.async_refresh()
    entry.async_on_unload(learned_brightness.async_track_hourly())

    # NOW do the first refresh - all entities are created and can handle the data
    # This prevents race conditions where entities try to access coordinator.data before it exists
    _LOGGER.debug("Performing first coordinator refresh (after platforms loaded)")
    _LOGGER.debug(
        "coordinator.data before refresh: %s",
        (
            "None"
            if coordinator.data is None
            else f"dict with {len(coordinator.data)} keys"
        ),
    )

    import time

    refresh_start = time.time()

    try:
        await coordinator.async_config_entry_first_refresh()
        _LOGGER.debug("async_config_entry_first_refresh succeeded")
    except RuntimeError as err:
        # During reload, entry is already LOADED, use async_refresh instead
        _LOGGER.debug(
            "async_config_entry_first_refresh failed (likely during reload): %s, using async_refresh instead",
            err,
        )
        await coordinator.async_refresh()

    refresh_duration = time.time() - refresh_start
    _LOGGER.debug(
        "First coordinator refresh completed in %.3f seconds. "
        "coordinator.data is now: %s",
        refresh_duration,
        (
            "None"
            if coordinator.data is None
            else f"dict with {len(coordinator.data)} keys"
        ),
    )

    # Trigger entity updates explicitly to ensure they get the data
    _LOGGER.debug("Triggering entity updates with coordinator.async_update_listeners()")
    coordinator.async_update_listeners()
    _LOGGER.debug("Entity updates triggered")

    # Register options update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    _LOGGER.info("Linus Brain integration setup completed successfully")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """
    Unload a config entry.

    This function is called when the integration is being removed or reloaded.
    It ensures proper cleanup of listeners and resources.

    Args:
        hass: Home Assistant instance
        entry: Config entry to unload

    Returns:
        True if unload was successful
    """
    _LOGGER.info("Unloading Linus Brain integration")

    # Unload platforms with graceful error handling
    # Some platforms might not have been loaded if setup failed
    unload_results = []
    for platform in PLATFORMS:
        try:
            result = await hass.config_entries.async_unload_platforms(entry, [platform])
            unload_results.append(result)
            _LOGGER.debug(f"Unloaded platform {platform}: {result}")
        except ValueError as err:
            # Platform was never loaded, this is OK during reload after failed setup
            _LOGGER.debug(f"Platform {platform} was not loaded, skipping: {err}")
            unload_results.append(True)  # Consider this successful
        except Exception as err:
            _LOGGER.error(f"Failed to unload platform {platform}: {err}")
            unload_results.append(False)

    unload_ok = all(unload_results)

    if unload_ok:
        # Only cleanup if entry data exists (might not exist if setup failed)
        if entry.entry_id in hass.data.get(DOMAIN, {}):
            entry_data = hass.data[DOMAIN][entry.entry_id]

            event_listener = entry_data.get("event_listener")
            if event_listener:
                await event_listener.async_stop_listening()

            rule_engine = entry_data.get("rule_engine")
            if rule_engine:
                await rule_engine.async_shutdown()

            hass.data[DOMAIN].pop(entry.entry_id)
        else:
            _LOGGER.debug("Entry data not found, setup may have failed previously")

        # Unload services if this was the last config entry
        if not hass.data.get(DOMAIN):
            await async_unload_services(hass)

        _LOGGER.info("Linus Brain integration unloaded successfully")
    else:
        _LOGGER.warning("Some platforms failed to unload, but continuing anyway")

    return unload_ok


async def _apply_consent_change(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Apply a change of the consent per data category, without any reload.

    The senders read the live entry.data on every request (TK-996), so only
    the buffer of light actions is left: a refused manual_actions empties it.

    Args:
        hass: Home Assistant instance
        entry: Config entry whose categories changed
    """
    _LOGGER.info("Consent per data category updated, applied without reload")
    if category_accepted(entry, CONSENT_MANUAL_ACTIONS):
        return
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    await coordinator.light_action_buffer.async_purge()


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Reload the config entry after an update of its options or data.

    A change of the consent per data category alone (TK-996) reloads nothing:
    it is applied in place by _apply_consent_change. Any other change of the
    options or the data (the reauth included) reloads as before.

    The reload goes through Home Assistant's config entry manager, which
    unloads then sets up the entry under its reload lock: two reloads asked at
    once run one after the other, never side by side. Calling
    async_unload_entry / async_setup_entry here directly ran a second setup
    next to the manager's one (two coordinators, two rule engines, two
    identity requests, TK-929).

    Args:
        hass: Home Assistant instance
        entry: Config entry to reload
    """
    loaded = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if loaded.get(RELOAD_SIGNATURE_KEY) == _reload_signature(entry):
        await _apply_consent_change(hass, entry)
        return
    _LOGGER.info("Reloading Linus Brain integration")
    hass.config_entries.async_schedule_reload(entry.entry_id)
