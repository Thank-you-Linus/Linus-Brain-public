"""
Constants for Linus Brain integration.

This module contains all constant values used throughout the integration.
"""

# Integration domain
DOMAIN = "linus_brain"

# Cloud destination, fixed by the integration: nothing to type at install.
#
# "No common key" (TK-194) reads as: no key to enter, and no common key that
# opens any data. The only key shipped is the project's publishable key:
# common to every copy and public (it sits in the public repository), it only
# serves auth/v1/signup. Every data request needs the access token of the
# anonymous identity that belongs to each home (anon role matrix of TK-193,
# proved by its A/B script: the common key alone is refused on every object).
# Never put a service_role / secret key here: a test refuses it.
SUPABASE_URL = "https://jbagujmkoyprneyevgqh.supabase.co"
SUPABASE_PUBLIC_KEY = "sb_publishable_GkS2OGn0_bFC9ZSaBCSt-g_9sH9u97S"

# Values of the `identity` attribute of sensor.linus_brain_cloud_health
# (coordinator.identity_state): the single definition, imported elsewhere
IDENTITY_OK = "ok"
IDENTITY_UNKNOWN = "unknown"
IDENTITY_REFUSED = "refused"
IDENTITY_NO_CONSENT = "no_consent"
# States in which nothing is sent to the cloud
IDENTITY_BLOCKING_STATES = (IDENTITY_REFUSED, IDENTITY_NO_CONSENT)

# Uniqueness basis of a config entry: one entry per Home Assistant
# installation, identified by homeassistant.helpers.instance_id (core.uuid).
# Used as the config entry unique_id, without any network request.
CONFIG_ENTRY_UNIQUE_ID_BASIS = "ha_installation_id"

# Config entry version: 2 drops the typed Supabase URL and key (TK-194)
CONFIG_ENTRY_VERSION = 2
# Minor version: 2 adds the consent per data category (TK-996,
# CONF_CONSENT_CATEGORIES)
CONFIG_ENTRY_MINOR_VERSION = 2

# Configuration keys
# Legacy (config entry v1 only): read by the v1 -> v2 migration, never written
CONF_SUPABASE_URL = "supabase_url"
CONF_SUPABASE_KEY = "supabase_key"
LEGACY_CREDENTIAL_KEYS = (CONF_SUPABASE_URL, CONF_SUPABASE_KEY, "url", "api_key")
CONF_USE_SUN_ELEVATION = "use_sun_elevation"
CONF_DARK_LUX_THRESHOLD = "dark_lux_threshold"
CONF_INACTIVE_TIMEOUT = "inactive_timeout"
CONF_OCCUPIED_THRESHOLD = "occupied_threshold"
CONF_OCCUPIED_INACTIVE_TIMEOUT = "occupied_inactive_timeout"
CONF_ENVIRONMENTAL_CHECK_INTERVAL = "environmental_check_interval"
CONF_PRESENCE_DETECTION_CONFIG = "presence_detection_config"

# Trust contract consent (stored in config entry data, never in options)
CONF_CONTRACT_ACCEPTED = "contract_accepted"
CONF_CONTRACT_VERSION = "contract_version"
CONF_CONTRACT_ACCEPTED_AT = "contract_accepted_at"
CONTRACT_VERSION = "1"
# Consent per data category (TK-996), next to the contract consent:
# entry.data[CONF_CONSENT_CATEGORIES] = {category: bool}. A category absent
# from it is refused; read it only through utils.consent.category_accepted.
CONF_CONSENT_CATEGORIES = "consent_categories"
# When the home last withdrew a category (TK-996), next to the categories:
# entry.data[CONF_CONSENT_WITHDRAWN_AT] = {category: ISO datetime (UTC)}.
# Written by the same entry update as the withdrawal, so it is as durable as
# the refusal itself: a light action buffered at or before it never leaves,
# even when the purge of the buffer could not be saved. Read it only through
# utils.consent.category_withdrawn_at.
CONF_CONSENT_WITHDRAWN_AT = "consent_withdrawn_at"
# Categories the home may refuse without losing the integration. The identity,
# the sign of life (last seen), the reads and the connection metadata are
# needed by the cloud service: they are never in this registry. The registry
# drives the boxes of the config and options flows and their translation keys
# (consent_<category>). A category added later (energy, for instance) starts
# unticked, existing entries included, until the home accepts it.
# The measured brightness rise left the registry with TK-990: the margin is
# learned locally, nothing of it is sent.
CONSENT_MANUAL_ACTIONS = "manual_actions"
CONSENT_CATEGORIES_REFUSABLE = (CONSENT_MANUAL_ACTIONS,)
# One page per language, linked by the translation of the user's language:
# fr.json links the French page, en.json the English one, and Home Assistant
# falls back to English for any language without its own translation, so every
# non-French user gets the English page. The site is passed as a placeholder
# and each translation adds its page path, because:
# - the flow cannot know the user's language, only the frontend does;
# - Home Assistant drops a translation whose placeholders differ from English;
# - hassfest refuses a URL written in translations/en.json.
# Tests check that each rendered link is CONTRACT_URL_FR / CONTRACT_URL_EN.
CONTRACT_SITE = "https://thankyou-linus.com"
CONTRACT_URL_FR = f"{CONTRACT_SITE}/contrat-de-confiance-linus-brain/"
CONTRACT_URL_EN = f"{CONTRACT_SITE}/en/linus-brain-trust-contract/"

# Learning phase: single definition, repeated word for word in PROMESSE.md,
# PROMISE.md and the issues.learning_phase translations (tests check it):
# "The learning phase starts when you accept the trust contract and lasts
# 28 days." Start = entry.data[CONF_CONTRACT_ACCEPTED_AT]; end = start +
# LEARNING_PHASE_DAYS, time alone. An entry without a readable date predates
# the consent: its phase is over. See utils/learning_phase.py.
LEARNING_PHASE_DAYS = 28
# The promise lives in the component, so the public export publishes it. Same
# placeholder pattern as CONTRACT_SITE: each translation adds its own page.
PROMISE_SITE = (
    "https://github.com/Thank-you-Linus/Linus-Brain-public"
    "/blob/master/custom_components/linus_brain"
)
PROMISE_URL_FR = f"{PROMISE_SITE}/PROMESSE.md"
PROMISE_URL_EN = f"{PROMISE_SITE}/PROMISE.md"

# Activity types
ACTIVITY_EMPTY = "empty"

# Environmental thresholds for darkness detection
DEFAULT_DARK_THRESHOLD_LUX = (
    20.0  # Default lux threshold below which area is considered dark
)
DEFAULT_DARK_THRESHOLD_SUN_ELEVATION = (
    3  # Default sun elevation (degrees) below which area is considered dark
)
# Dead band of the dark state: an area that is dark becomes bright only above
# dark threshold + this margin (not an option). Between the two limits the state does
# not change, so the lamps' own light cannot flip it back and forth.
# Only while a light of the area is on (decision of 2026-11-09): with every light off,
# the dark threshold alone decides.
# Default of the automatic lighting app's bright_margin_lux (issue #50: the cloud
# carries it, see utils/lighting_settings.py; at least 0)
BRIGHT_MARGIN_LUX = 130.0
# Brightness margin learned per area (issue #50, step 2, TK-956; local since TK-990).
# Brain measures the lux jump of a turn-on made by Linus Brain itself (its own
# Context, never a lux variation), keeps the jumps in Home Assistant
# (utils/light_jump.LightJumpStore) and computes from them a margin per area on
# the spot (utils/light_jump.margin_from_jumps), which replaces the app's
# bright_margin_lux in that area. Nothing of it goes to the cloud.
# Values proposed by the session of 2026-12-23, adjustable:
# - the reading that measures the jump is taken this long after the turn-on, and
#   any other light change of the area in that time cancels the measure
LIGHT_JUMP_WINDOW_SECONDS = 120
# - the area's illuminance must have stayed within +/- this for that long before
#   the turn-on (natural light stable)
LIGHT_JUMP_STABLE_SECONDS = 120
LIGHT_JUMP_STABLE_TOLERANCE_LUX = 15.0
# - other turn-ons of the same Linus Brain call (its Context or a child of it:
#   its other lights, a group's members) within this delay belong to the same
#   measure; a turn-on by another call cancels it
LIGHT_JUMP_GROUP_SECONDS = 5
# - the rule of the margin, the one the cloud applied until TK-990
#   (migrations/2026-12-23_00-00_light_jumps/migration.sql, withdrawn): the last
#   LIGHT_JUMP_KEPT jumps of the area are kept and read; from LIGHT_JUMP_MIN_SAMPLES
#   of them the margin is their median * LIGHT_JUMP_SAFETY_FACTOR, rounded up to
#   0.1 lx (a decimal string: the computation is done in Decimal, as numeric in SQL)
LIGHT_JUMP_KEPT = 20
LIGHT_JUMP_MIN_SAMPLES = 5
LIGHT_JUMP_SAFETY_FACTOR = "1.25"
# Manual adjustment of a light already on (brightness, color temperature, color,
# TK-991): the values of one gesture (a slider dragged) are grouped per light in a
# sliding window, re-armed by each new value; the final value goes to the cloud
# this long after the last one
LIGHT_ADJUSTMENT_WINDOW_SECONDS = 3
# A manual light action corrects Linus Brain when it goes against Brain's last
# light action in the same area at most this long before it (TK-992, fixed, not
# configurable); the promise says "10 minutes"
BRAIN_CORRECTION_WINDOW_SECONDS = 600
# Delay before brightness turns the lights off, whatever the activity's timeout.
# Default of the automatic lighting app's exit_delay_seconds (issue #50, at least 60 s)
ENVIRONMENTAL_EXIT_DELAY_SECONDS = 300
# After a brightness turn-off call ends, a BRIGHT reading in this time does not judge
# the turn-off: lamps that fade out, a group whose bulbs report one by one, a sensor
# that reports late can still show the lamps' light. A DARK reading judges it at any
# time, until the area is empty (decision of 2026-11-09)
BRIGHT_OFF_SETTLE_SECONDS = 120
# Default minimum delay (seconds) between two turn-ons caused by darkness (option
# environmental_check_interval); turning off for brightness waits the app's exit delay instead
DEFAULT_ENVIRONMENTAL_CHECK_INTERVAL = 30

# Brightness of the automatic turn-on per area (issue public#5):
# number.linus_brain_default_brightness_<area>. The household's value always
# wins; else the value the cloud learned from the manual brightness adjustments
# (TK-994, last known value kept while the cloud is unreachable); else full
# brightness. The synced app never changes it.
DEFAULT_TURN_ON_BRIGHTNESS_PCT = 100
TURN_ON_BRIGHTNESS_MIN_PCT = 1
TURN_ON_BRIGHTNESS_MAX_PCT = 100
TURN_ON_BRIGHTNESS_STEP_PCT = 1
# Learned turn-on brightness (TK-994): read every hour (and at setup, at the
# Sync button, when the cloud comes back); the signal tells each area's number
# entity to read the applied value again
LEARNED_TURN_ON_BRIGHTNESS_REFRESH_SECONDS = 3600
SIGNAL_TURN_ON_BRIGHTNESS_UPDATED = f"{DOMAIN}_turn_on_brightness_updated"

# Cloud recovery (degraded mode -> nominal mode)
RECOVERY_PROBE_INTERVAL = 60  # Interval (seconds) between cloud availability probes used to detect the return to nominal mode

# Default activity types for dynamic activity detection system
DEFAULT_ACTIVITY_TYPES = {
    "empty": {
        "activity_id": "empty",
        "activity_name": "No Activity",
        "description": "No presence detected in area",
        "detection_conditions": [],
        "duration_threshold_seconds": 0,
        "timeout_seconds": 0,
        "transition_to": None,
        "is_transition_state": False,
        "is_system": True,
    },
    "inactive": {
        "activity_id": "inactive",
        "activity_name": "Inactive",
        "description": "Transition state after movement stops, before area becomes empty",
        "detection_conditions": [],
        "duration_threshold_seconds": 0,
        "timeout_seconds": 60,
        "transition_to": "empty",
        "is_transition_state": True,
        "is_system": True,
    },
    "movement": {
        "activity_id": "movement",
        "activity_name": "Movement Detected",
        "description": "Short-term presence in area (motion, occupancy, or presence detected)",
        "detection_conditions": [
            {
                "condition": "or",
                "conditions": [
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "motion",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "occupancy",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "presence",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "media_player",
                        "state": "playing",
                    },
                ],
            }
        ],
        "duration_threshold_seconds": 0,
        "timeout_seconds": 1,
        "transition_to": "inactive",
        "is_transition_state": False,
        "is_system": True,
    },
    "occupied": {
        "activity_id": "occupied",
        "activity_name": "Occupied",
        "description": "Long-term presence in area (person staying, occupancy/presence detected, or media playing)",
        "detection_conditions": [
            {
                "condition": "or",
                "conditions": [
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "motion",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "occupancy",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "binary_sensor",
                        "device_class": "presence",
                        "state": "on",
                    },
                    {
                        "condition": "state",
                        "domain": "media_player",
                        "state": "playing",
                    },
                ],
            }
        ],
        "duration_threshold_seconds": 300,
        "timeout_seconds": 300,
        "transition_to": "inactive",
        "is_transition_state": False,
        "is_system": True,
    },
}

# Feature flags available for apps
AVAILABLE_FEATURES = {
    "automatic_lighting": {
        "app_id": "automatic_lighting",
        "name": "Automatic Lighting",
        "description": "Allume automatiquement les lumières en cas de mouvement",
        "default_enabled": False,  # OFF par défaut comme demandé
        "required_domains": ["light"],  # Only create switch for areas with lights
    }
}

# Default automatic_lighting app (ultimate fallback)
DEFAULT_AUTOLIGHT_APP = {
    "app_id": "automatic_lighting",
    "app_name": "Automatic Lighting",
    "description": "Turn lights on when movement detected in dark conditions, turn off when empty",
    "required_domains": ["light"],
    "recommended_sensors": ["motion", "illuminance"],
    "created_by": "system",
    # App-level lighting settings (issue #50, step 1), read by utils/lighting_settings.py
    "bright_margin_lux": BRIGHT_MARGIN_LUX,
    "exit_delay_seconds": ENVIRONMENTAL_EXIT_DELAY_SECONDS,
    "activity_actions": {
        "movement": {
            "activity_id": "movement",
            "conditions": [
                {
                    "condition": "area_state",
                    "area_id": "current",
                    "attribute": "is_dark",
                    "description": "Area is dark (lux < darkness threshold (option, default 20 lx) OR sun < 3°)",
                }
            ],
            "actions": [
                {
                    "service": "light.turn_on",
                    "domain": "light",
                    "area": "current",
                    "data": {"brightness_pct": 100},
                    "description": "Turn on lights at full brightness",
                }
            ],
            "on_exit": [
                {
                    "service": "light.turn_off",
                    "domain": "light",
                    "area": "current",
                    "description": "Turn off lights when conditions no longer met",
                }
            ],
            "logic": "and",
            "description": "Turn on lights at full brightness when movement detected AND area is dark",
        },
        # Same as movement, as in the cloud app (migration
        # 2025-11-16_step2_add_occupied_and_update_activities.sql): an area turns
        # occupied after 5 minutes of presence, and brightness must still be able
        # to turn its lights off, and the self-correction to turn them back on
        # (issue #46, decided by Julien on 2026-12-22)
        "occupied": {
            "activity_id": "occupied",
            "conditions": [
                {
                    "condition": "area_state",
                    "area_id": "current",
                    "attribute": "is_dark",
                    "description": "Area is dark (lux < darkness threshold (option, default 20 lx) OR sun < 3°)",
                }
            ],
            "actions": [
                {
                    "service": "light.turn_on",
                    "domain": "light",
                    "area": "current",
                    "data": {"brightness_pct": 100},
                    "description": "Turn on lights at full brightness",
                }
            ],
            "on_exit": [
                {
                    "service": "light.turn_off",
                    "domain": "light",
                    "area": "current",
                    "description": "Turn off lights when area becomes bright",
                }
            ],
            "logic": "and",
            "description": "Turn on lights at full brightness when occupied AND area is dark; turn off when area becomes bright",
        },
        "inactive": {
            "activity_id": "inactive",
            "conditions": [
                {
                    "condition": "area_state",
                    "area_id": "current",
                    "attribute": "is_dark",
                    "description": "Area is dark (lux < darkness threshold (option, default 20 lx) OR sun < 3°)",
                }
            ],
            "actions": [
                {
                    "service": "light.turn_on",
                    "domain": "light",
                    "area": "current",
                    "filter_entities_by_state": "on",
                    "data": {"brightness_step_pct": -10},
                    "description": "Dim lights by 10% (only lights that are ON)",
                }
            ],
            "on_exit": [
                {
                    "service": "light.turn_off",
                    "domain": "light",
                    "area": "current",
                    "description": "Turn off lights when conditions no longer met",
                }
            ],
            "logic": "and",
            "description": "Dim lights by 10% when area becomes inactive (only affects lights that are ON)",
        },
        "empty": {
            "activity_id": "empty",
            "conditions": [],
            "actions": [
                {
                    "service": "light.turn_off",
                    "domain": "light",
                    "area": "current",
                    "description": "Turn off lights",
                }
            ],
            "logic": "and",
            "description": "Turn off lights when area is empty",
        },
    },
}


# Monitored domains for entity discovery and tracking
# Maps domain to list of device_classes (empty list = monitor all entities in that domain)
MONITORED_DOMAINS = {
    "binary_sensor": ["motion", "occupancy", "presence"],  # Presence detection
    "media_player": [],  # Media player presence detection (all media players)
    "sensor": [
        "humidity",
        "illuminance",
        "temperature",
    ],  # Environmental sensors for insights
}

# Light action buffer (learned actions not yet acknowledged by the cloud)
LIGHT_ACTION_BUFFER_MAX_ENTRIES = 100  # FIFO bound: oldest entries evicted first
LIGHT_ACTION_BUFFER_MAX_ATTEMPTS = 5  # Failed replays before an entry is discarded

# Presence detection domains for activity tracking
# Only includes domains/device_classes used for presence/movement detection
PRESENCE_DETECTION_DOMAINS = {
    "binary_sensor": [
        "motion",
        "occupancy",
        "presence",
    ],  # Motion, occupancy, and presence sensors
    "media_player": [],  # Media players (playing state indicates presence)
}

# Default presence detection configuration
# Maps detection type to domain/device_class/state combinations
DEFAULT_PRESENCE_DETECTION_CONFIG = {
    "motion": {
        "domain": "binary_sensor",
        "device_class": "motion",
        "state": "on",
        "enabled": True,
    },
    "presence": {
        "domain": "binary_sensor",
        "device_class": "presence",
        "state": "on",
        "enabled": True,
    },
    "occupancy": {
        "domain": "binary_sensor",
        "device_class": "occupancy",
        "state": "on",
        "enabled": True,
    },
    "media_playing": {
        "domain": "media_player",
        "device_class": None,
        "state": ["playing", "on"],
        "enabled": True,
    },
}

# Available presence detection options for UI multi-select
PRESENCE_DETECTION_OPTIONS = {
    "motion": "Motion sensors (binary_sensor.motion)",
    "presence": "Presence sensors (binary_sensor.presence)",
    "occupancy": "Occupancy sensors (binary_sensor.occupancy)",
    "media_playing": "Media players (state: playing/on)",
}


# Insight sensor configuration
# Maps insight_type to HA sensor properties for display
# This enables future insight types without code changes
INSIGHT_SENSOR_CONFIG = {
    "dark_threshold_lux": {
        "device_class": "illuminance",  # SensorDeviceClass.ILLUMINANCE
        "unit": "lx",
        "icon": "mdi:brightness-5",
        "translation_key": "dark_threshold",
        "value_path": ["threshold"],  # Path in insight["value"] to extract number
    },
    "bright_threshold_lux": {
        "device_class": "illuminance",
        "unit": "lx",
        "icon": "mdi:brightness-7",
        "translation_key": "bright_threshold",
        "value_path": ["threshold"],
    },
    "default_brightness_pct": {
        "device_class": None,  # No standard device class for percentage
        "unit": "%",
        "icon": "mdi:brightness-percent",
        "translation_key": "default_brightness",
        "value_path": ["brightness"],
    },
    # Generic fallback for unknown insight types
    "_default": {
        "device_class": None,
        "unit": None,
        "icon": "mdi:information",
        "translation_key": "insight",
        "value_path": None,  # Will use entire value dict
    },
}

# Enabled insight types for sensor creation
# Currently only dark_threshold is enabled
# To enable more: add "bright_threshold_lux", "default_brightness_pct", etc.
ENABLED_INSIGHT_SENSORS = ["dark_threshold_lux"]


def get_insight_value(insight_data: dict, value_path: list[str] | None):
    """
    Extract value from insight data using path.

    Args:
        insight_data: Full insight dict with "value" key
        value_path: Path through nested dicts (e.g., ["threshold"])

    Returns:
        Extracted value or None

    Example:
        >>> insight = {"value": {"threshold": 20}, "confidence": 0.85}
        >>> get_insight_value(insight, ["threshold"])
        20
    """
    if value_path is None:
        return insight_data.get("value")

    current = insight_data.get("value", {})
    for key in value_path:
        if isinstance(current, dict):
            current = current.get(key)
        else:
            return None
    return current


# Load manifest data at module import time (before async context)
# This avoids blocking I/O warnings when accessing manifest during entity setup
def _load_manifest_data() -> dict[str, str]:
    """
    Load manifest data from manifest.json file.

    This function is called once at module import time, before any async code runs.

    Returns:
        Dictionary with manifest fields like version, documentation_url, etc.
    """
    import json
    from pathlib import Path

    manifest_path = Path(__file__).parent / "manifest.json"
    try:
        with open(manifest_path) as f:
            manifest = json.load(f)
            return {
                "version": manifest.get("version", "unknown"),
                "documentation": manifest.get("documentation", ""),
            }
    except Exception:
        return {
            "version": "unknown",
            "documentation": "https://github.com/Thank-you-Linus/Linus-Brain-public",
        }


# Load manifest once at module import (synchronous context, before async event loop)
_MANIFEST_DATA = _load_manifest_data()


def _get_manifest_data() -> dict[str, str]:
    """
    Get manifest data (loaded at import time).

    Returns:
        Dictionary with manifest fields like version, documentation_url, etc.
    """
    return _MANIFEST_DATA


def get_area_device_info(entry_id: str, area_id: str, area_name: str) -> dict:
    """
    Get device_info for an area-specific Linus Brain device.

    Creates a device per area that groups all Linus Brain entities for that area:
    - Area context sensor
    - Feature switches (automatic_lighting, etc.)

    The returned DeviceInfo carries no parent link: neither `via_device`
    (deprecated in HA 2026.9, breaks in 2027.8) nor `via_device_id` (unknown
    before HA 2026.8). The link to the main device is set through the device
    registry by utils.device_link.async_link_to_integration_device, called by
    each area entity once it is added.

    Args:
        entry_id: Config entry ID
        area_id: Home Assistant area ID
        area_name: Human-readable area name

    Returns:
        Device info dictionary for device registry
    """
    manifest = _get_manifest_data()

    return {
        "identifiers": {(DOMAIN, f"{entry_id}_{area_id}")},
        "name": f"Linus Brain - {area_name}",
        "manufacturer": "Linus Brain",
        "model": "Area Intelligence",
        "sw_version": manifest["version"],
        # Note: suggested_area removed - devices are assigned via device_registry migration
        # This prevents creating duplicate areas when area_id is a hash
        "configuration_url": f"{manifest['documentation']}/blob/master/docs/QUICKSTART.md",
    }


def get_integration_device_info(entry_id: str) -> dict:
    """
    Get device_info for the main Linus Brain integration device.

    This is the parent device that shows integration-wide sensors:
    - Last sync time
    - Cloud health
    - Total areas monitored

    Args:
        entry_id: Config entry ID

    Returns:
        Device info dictionary for device registry
    """
    from homeassistant.helpers.device_registry import DeviceEntryType

    manifest = _get_manifest_data()

    return {
        "identifiers": {(DOMAIN, entry_id)},
        "name": "Linus Brain",
        "manufacturer": "Linus Brain",
        "model": "Automation Engine",
        "sw_version": manifest["version"],
        "entry_type": DeviceEntryType.SERVICE,
        "configuration_url": f"{manifest['documentation']}/blob/master/docs/QUICKSTART.md",
    }
