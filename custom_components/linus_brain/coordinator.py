"""
Data Update Coordinator for Linus Brain

This module collects the state of the areas and talks to the Linus cloud.
It uses Home Assistant's DataUpdateCoordinator pattern to:
- Aggregate the state of the areas for the local sensors (never sent to the
  cloud, see docs/CLOUD_DATA.md)
- Provide a central point for data access
- Handle update errors gracefully
- Send the sign of life of the installation, at most once per local day
- Resolve the cloud identity of the installation, one request at a time per
  Home Assistant (lock shared by every coordinator, in hass.data)
"""

import asyncio
import logging
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    IDENTITY_NO_CONSENT,
    IDENTITY_OK,
    IDENTITY_REFUSED,
    IDENTITY_UNKNOWN,
)
from .utils.activity_tracker import ActivityTracker
from .utils.app_storage import AppStorage
from .utils.area_manager import AreaManager
from .utils.brain_corrections import BrainActionLog
from .utils.condition_evaluator import ConditionEvaluator
from .utils.consent import category_accepted
from .utils.entity_resolver import EntityResolver
from .utils.feature_flag_manager import FeatureFlagManager
from .utils.instance_store import InstanceStore
from .utils.light_action_buffer import LightActionBuffer
from .utils.supabase_client import IdentityRefused, SupabaseClient

_LOGGER = logging.getLogger(__name__)

# Heartbeat disabled - using event-driven architecture via EventListener and timeout handlers
# The coordinator only updates when explicitly triggered by:
# - EventListener (entity state changes)
# - ActivityTracker timeout handlers
# - Manual service calls
UPDATE_INTERVAL = None

# hass.data key of the identity lock shared by every coordinator of one Home
# Assistant (one installation, one cloud identity)
IDENTITY_LOCK_KEY = "linus_brain_identity_lock"

# How far ahead of today the stored day of the last sign of life is believed:
# two time zones are at most 26 hours apart, so two calendar days
MAX_LAST_SEEN_DAYS_AHEAD = 2


# Server setting named by the single warning of a refused identity
_REFUSAL_HINTS = {
    "captcha_failed": "disable CAPTCHA protection in the Supabase Auth settings",
    "anonymous_provider_disabled": (
        "enable anonymous sign-ins in the Supabase Auth settings"
    ),
    "signup_disabled": "enable sign-ups in the Supabase Auth settings",
    "42501": (
        "the installation is blocked (remove it from blocked_installations) or "
        "attached to another identity without a valid recovery secret (see the "
        "recovery procedure of migrations/2026-10-24_00-00_instance_identity_rls/"
        "README.md), then call sync_now"
    ),
    "default": "check the Supabase Auth settings of the project",
}


class IdentityUnavailable(Exception):
    """No instance identity right now (cloud unreachable, no consent...)."""


class LinusBrainCoordinator(DataUpdateCoordinator):
    """
    Coordinator for managing Linus Brain data updates.

    This coordinator:
    - Collects presence data from all areas every 1 minute
    - Sends the daily sign of life of the installation
    - Provides data to sensor entities
    - Handles errors and retries
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: Any = None,
        cloud_enabled: bool = True,
    ) -> None:
        """
        Initialize the coordinator.

        The cloud destination is fixed by the integration (const.SUPABASE_URL),
        never read from the config entry.

        Args:
            hass: Home Assistant instance
            config_entry: Config entry for user preferences
            cloud_enabled: False while the trust contract is not accepted:
                nothing is sent to the cloud and no identity is requested
        """
        super().__init__(
            hass,
            _LOGGER,
            name="Linus Brain",
            update_interval=UPDATE_INTERVAL,
            config_entry=config_entry,
        )

        # Persisted identity and anonymous session (survive restarts, avoid a
        # cloud round-trip)
        self._instance_store = InstanceStore(hass)
        self._identity_loaded: bool = False
        # Shared by every coordinator of this Home Assistant: two setups of
        # the same installation side by side must not ask for two identities
        # (two anonymous users, the second one refused 42501, TK-929). The
        # second one waits, then adopts the identity the first one saved.
        self._identity_lock: asyncio.Lock = hass.data.setdefault(
            IDENTITY_LOCK_KEY, asyncio.Lock()
        )
        self._recovery_secret: str | None = None
        # Local day (ISO) of the last sign of life, reserved in the store
        self._last_seen_day: str | None = None
        # The local instance_id was confirmed by the cloud for this identity
        self._instance_verified: bool = False

        # Identity state exposed by sensor.linus_brain_cloud_health:
        # ok | unknown | refused | no_consent
        self.identity_state: str = (
            IDENTITY_UNKNOWN if cloud_enabled else IDENTITY_NO_CONSENT
        )
        self.identity_reason: str | None = None

        # Initialize app storage (must be before activity_tracker, and before the
        # area manager, which reads the automatic lighting app's brightness margin)
        self.app_storage = AppStorage(hass)

        # Initialize managers
        self.area_manager = AreaManager(
            hass, config_entry=config_entry, app_storage=self.app_storage
        )
        # Consent per data category (TK-996): read from the live entry.data on
        # every request, so a change in the options applies without a reload;
        # without an entry, every category is refused
        self.supabase_client = SupabaseClient(
            hass,
            cloud_enabled=cloud_enabled,
            on_session_change=self._instance_store.async_save_session,
            category_allowed=(
                (lambda category: category_accepted(config_entry, category))
                if config_entry is not None
                else None
            ),
        )

        # Initialize feature flag manager
        self.feature_flag_manager = FeatureFlagManager()

        # Initialize utilities for activity tracker
        self.entity_resolver = EntityResolver(hass)
        self.condition_evaluator = ConditionEvaluator(
            hass, self.entity_resolver, None, self.area_manager
        )

        # Initialize activity tracker with app_storage
        self.activity_tracker = ActivityTracker(
            hass, self.app_storage, self.condition_evaluator
        )

        # Now update condition_evaluator to reference activity_tracker
        self.condition_evaluator.activity_tracker = self.activity_tracker

        # Statistics
        self.last_sync_time: str | None = None
        self.sync_count: int = 0
        self.error_count: int = 0

        # Instance management for multi-instance support
        self.instance_id: str | None = None
        self.ha_installation_id: str | None = None

        # Learned light actions awaiting delivery to the cloud (survives restarts)
        self.light_action_buffer = LightActionBuffer(hass)

        # Linus Brain's last light action per area, in memory only, to mark
        # the manual actions that correct it (TK-992)
        self.brain_action_log = BrainActionLog()

        # Last triggered rules tracking (area_id -> rule_info)
        self.last_rules: dict[str, dict[str, Any]] = {}

        # Active presence entities tracking (area_id -> list of entity_ids)
        self.active_presence_entities: dict[str, list[str]] = {}

        # Previous activity tracking (area_id -> previous_activity)
        self.previous_activities: dict[str, str] = {}

        # Rule engine reference (set by __init__.py after initialization)
        self.rule_engine: Any | None = None
        self.cloud_recovery: Any | None = None

    async def _async_update_data(self) -> dict[str, Any]:
        """
        Refresh the local data (on demand: UPDATE_INTERVAL is None).

        1. Collects current state of all areas
        2. Returns aggregated data for sensors

        Nothing of it is sent to the cloud (TK-995).

        Returns:
            Dictionary containing area states and statistics

        Raises:
            UpdateFailed: If data update fails
        """
        try:
            _LOGGER.debug(
                "🔧 [COORDINATOR DEBUG] _async_update_data called. "
                "Current self.data = %s",
                "None" if self.data is None else f"dict with {len(self.data)} keys",
            )
            _LOGGER.debug("Starting periodic data update (heartbeat)")

            # Get current state of all areas
            area_states = await self.area_manager.get_all_area_states()

            # Update activity tracker for each area
            for area_data in area_states:
                area_id = area_data.get("area_id")
                if area_id and isinstance(area_id, str):
                    active_entities = area_data.get("active_presence_entities", [])
                    old_activity = self.last_rules.get(area_id, {}).get("activity")

                    # Activities (movement/inactive/empty) always work regardless of feature flags
                    activity = await self.activity_tracker.async_evaluate_activity(
                        area_id
                    )

                    # Store active presence entities
                    self.active_presence_entities[area_id] = active_entities
                    _LOGGER.debug(
                        f"Area {area_id}: active_presence_entities = {active_entities}"
                    )

                    # Trigger rule engine if activity changed
                    if activity != old_activity and self.rule_engine:
                        _LOGGER.debug(
                            f"Heartbeat detected activity change for {area_id}: {old_activity} -> {activity}"
                        )
                        self.previous_activities[area_id] = (
                            old_activity if old_activity else "empty"
                        )
                        await self.rule_engine._async_evaluate_and_execute(area_id)

            _LOGGER.debug(f"Collected data for {len(area_states)} areas")

            # Presence data sync disabled - not needed for current usage
            # The activity tracking works in-memory via ActivityTracker
            success_count = len(area_states)

            # Update statistics
            self.last_sync_time = dt_util.utcnow().isoformat()
            self.sync_count += 1

            _LOGGER.info(
                f"Heartbeat completed: {success_count}/{len(area_states)} areas synced"
            )

            # Return data for sensors and diagnostics
            return {
                "area_states": area_states,
                "last_sync": self.last_sync_time,
                "sync_count": self.sync_count,
                "error_count": self.error_count,
                "areas_synced": success_count,
                "total_areas": len(area_states),
                "instance_id": self.instance_id,
                "last_rules": self.last_rules,
            }

        except Exception as err:
            self.error_count += 1
            _LOGGER.error(f"Error during data update: {err}")
            raise UpdateFailed(f"Error fetching data: {err}")

    async def async_send_area_update(self, area: str) -> None:
        """
        Send an immediate update for a specific area.

        This is called when an entity state change is detected (not during heartbeat).

        Args:
            area: The area ID to update
        """
        try:
            _LOGGER.debug(f"Sending immediate update for area: {area}")

            # Get current state for this specific area
            area_data = await self.area_manager.get_area_state(area)

            if area_data:
                # Update activity tracker
                area_id = area_data.get("area_id")
                if area_id and isinstance(area_id, str):
                    active_entities = area_data.get("active_presence_entities", [])

                    # Activities (movement/inactive/empty) always work regardless of feature flags
                    activity = await self.activity_tracker.async_evaluate_activity(
                        area_id
                    )

                    if activity is not None:
                        _LOGGER.debug(f"Updated activity for {area_id}: {activity}")
                    else:
                        _LOGGER.debug(
                            f"Skipped activity evaluation for disabled area {area_id}"
                        )

                    # Store active presence entities
                    self.active_presence_entities[area_id] = active_entities
                    _LOGGER.debug(
                        f"Area {area_id}: active_presence_entities = {active_entities}"
                    )

                    # Trigger rule engine evaluation for this area
                    # Activities always trigger, but automation rules only execute if features are enabled
                    if True:
                        old_activity = self.last_rules.get(area_id, {}).get("activity")
                        self.previous_activities[area_id] = (
                            old_activity if old_activity else "empty"
                        )
                        _LOGGER.info(
                            f"Triggering rule engine evaluation for {area_id} (activity: {activity})"
                        )
                        if self.rule_engine is not None:
                            await self.rule_engine._async_evaluate_and_execute(area_id)
                    else:
                        _LOGGER.debug(
                            f"NOT triggering rule engine for {area_id}: area not enabled or feature flag check failed"
                        )

                    # Trigger sensor update for this area only
                    self.async_update_listeners()

                # Presence data sync disabled - not needed for current usage
                _LOGGER.debug(f"Successfully updated activity for area: {area}")
            else:
                _LOGGER.warning(f"No data available for area: {area}")

        except Exception as err:
            _LOGGER.error(f"Failed to send update for area {area}: {err}")
            # Don't raise - we don't want to break the event listener

    async def async_fetch_rules(self) -> list[dict[str, Any]]:
        """
        Fetch automation rules from Supabase.

        This is a placeholder for future AI-generated rule retrieval.
        Rules will be generated by the AI agent analyzing presence patterns.

        Returns:
            List of automation rules
        """
        try:
            _LOGGER.debug("Fetching automation rules from Supabase")
            rules = await self.supabase_client.fetch_rules()

            # None means Supabase is unavailable (not "no rule") - must be
            # checked before len(), an empty list is a valid answer
            if rules is None:
                _LOGGER.warning("Supabase unavailable - no automation rules retrieved")
                return []

            _LOGGER.info(f"Retrieved {len(rules)} automation rules")
            return rules
        except Exception as err:
            _LOGGER.error(f"Failed to fetch rules: {err}")
            return []

    async def async_fetch_and_sync_rules(self) -> None:
        """
        Fetch rules from Supabase and sync to local storage.

        This method is called by the fetch_rules service to:
        1. Ensure instance ID is available
        2. Fetch rules from Supabase for this instance (grouped by area/activity)
        3. Save rules to local storage (one entry per area with all activity types)
        """
        from .utils.local_storage import LocalStorage

        try:
            instance_id = await self.get_or_create_instance_id()
            _LOGGER.debug(f"Fetching rules for instance: {instance_id}")

            rules_by_area = await self.supabase_client.fetch_rules_for_instance(
                instance_id
            )

            # None means Supabase is unavailable - checked before falsiness,
            # since {} ("cloud has no rule") is falsy too
            if rules_by_area is None:
                _LOGGER.warning(
                    "Supabase unavailable - keeping rules already in local storage"
                )
                return

            if rules_by_area:
                storage = LocalStorage(self.hass)
                await storage.async_load()

                total_rules = 0
                for area_id, activity_rules in rules_by_area.items():
                    rule_data = {
                        "area": area_id,
                        "activity_rules": activity_rules,
                        "enabled": True,
                    }

                    await storage.async_set_rule(area_id, rule_data)
                    total_rules += len(activity_rules)

                _LOGGER.info(
                    f"Synced {total_rules} rules across {len(rules_by_area)} areas from Supabase"
                )
            else:
                _LOGGER.info("No rules fetched from Supabase")

        except Exception as err:
            _LOGGER.error(f"Failed to fetch and sync rules: {err}")

    def get_area_activity(self, area_id: str) -> str | None:
        """
        Get the current activity for an area.

        Args:
            area_id: The area ID to check

        Returns:
            The current activity name, or None if not found
        """
        return self.last_rules.get(area_id, {}).get("activity")

    def identity_pending(self) -> bool:
        """
        Tell whether an identity pass is due (memory read, no I/O).

        Returns:
            True when the cloud is enabled, the identity is not refused, and
            no instance is attached to a held anonymous session yet
        """
        if self.identity_state in (IDENTITY_REFUSED, IDENTITY_NO_CONSENT):
            return False
        client = self.supabase_client
        return (
            self.instance_id is None
            or not client.has_session()
            or client.session_needs_attach
        )

    def async_rearm_identity(self) -> None:
        """
        Allow one new identity attempt after a refusal (sync_now service).

        No probe ever calls this: a refused identity is only retried on a
        restart or on an explicit sync_now.
        """
        if self.identity_state == IDENTITY_REFUSED:
            _LOGGER.info("Identity refusal cleared by sync_now: one new attempt")
            self.identity_state = IDENTITY_UNKNOWN
            self.identity_reason = None
            self.supabase_client.cloud_enabled = True

    def _mark_refused(self, reason: str) -> None:
        """
        Enter the refused state, warning once with the server setting to fix.

        Args:
            reason: Raw refusal code (e.g. "42501", "captcha_failed")
        """
        if self.identity_state != IDENTITY_REFUSED:
            hint = _REFUSAL_HINTS.get(reason, _REFUSAL_HINTS["default"])
            _LOGGER.warning(
                f"Cloud identity refused ({reason}): nothing is sent to the cloud "
                f"until a restart or the linus_brain.sync_now service; {hint}"
            )
        self.identity_state = IDENTITY_REFUSED
        self.identity_reason = reason
        # Nothing at all goes to the cloud while refused (data, probe, auth)
        self.supabase_client.cloud_enabled = False

    async def _async_load_identity(self) -> None:
        """Load the persisted identity, session and secret once, without I/O."""
        if self._identity_loaded:
            return
        self._identity_loaded = True

        stored = await self._instance_store.async_load()
        stored_ha_id = stored.get("ha_installation_id")

        if not self.ha_installation_id:
            # core.uuid unavailable: fall back to the persisted fingerprint
            # instead of raising, so setup can still complete.
            self.ha_installation_id = stored_ha_id

        # Only adopt what belongs to THIS installation: a backup restored
        # elsewhere must not claim another home's cloud identity. A session
        # saved before the first register has no fingerprint yet: it is ours.
        if stored_ha_id and stored_ha_id != self.ha_installation_id:
            return

        self.supabase_client.restore_session(stored)
        self._recovery_secret = stored.get("recovery_secret")
        self._last_seen_day = stored.get("last_seen_day")
        if self.instance_id is None and stored.get("instance_id") and stored_ha_id:
            self.instance_id = stored["instance_id"]
            _LOGGER.info(f"Restored persisted instance: {self.instance_id}")

    async def get_or_create_instance_id(self) -> str:
        """
        Get, register or reclaim the instance ID of this HA installation.

        The installation is identified by HA core.uuid and attached to this
        home's anonymous identity (register_instance / reclaim_instance of
        TK-193). Order, under a lock:
        1. session + local instance_id: the cloud is asked once whether it
           still attaches that instance to us; [] (orphan) drops it
        2. new session, or no local instance, + recovery secret:
           reclaim_instance; 42501 -> register
        3. otherwise: register_instance

        Returns:
            The instance ID (UUID) for this HA installation; while the cloud
            is unreachable, a locally known instance_id is returned as is

        Raises:
            IdentityRefused: The cloud refuses this installation (no retry
                until a restart or sync_now)
            IdentityUnavailable: No identity right now (cloud unreachable,
                trust contract not accepted, store write failure)
        """
        if self.identity_state == IDENTITY_NO_CONSENT:
            raise IdentityUnavailable("trust contract not accepted")
        if self.identity_state == IDENTITY_REFUSED:
            raise IdentityRefused(self.identity_reason or "refused")

        async with self._identity_lock:
            if self.identity_state == IDENTITY_REFUSED:
                raise IdentityRefused(self.identity_reason or "refused")
            try:
                return await self._async_resolve_identity()
            except IdentityRefused as err:
                self._mark_refused(err.reason)
                raise

    async def _async_resolve_identity(self) -> str:
        """Run one identity pass. Must be called with the identity lock held."""
        if not self.ha_installation_id:
            self.ha_installation_id = self.hass.data.get("core.uuid")
        await self._async_load_identity()
        client = self.supabase_client

        # 1. Known instance on a held, already attached session
        if (
            self.instance_id is not None
            and client.has_session()
            and not client.session_needs_attach
        ):
            if not self._instance_verified:
                owned = await client.instance_is_owned(self.instance_id)
                if owned is False:
                    _LOGGER.warning(
                        f"Instance {self.instance_id} is not attached to this "
                        "installation's identity in the cloud: reclaiming it"
                    )
                    self.instance_id = None
                    await self._instance_store.async_forget_instance()
                elif owned:
                    self._instance_verified = True

            if self.instance_id is not None:
                if self._instance_verified:
                    self.identity_state = IDENTITY_OK
                    await self._async_daily_sign_of_life(self.instance_id)
                return self.instance_id

        if not self.ha_installation_id:
            raise IdentityUnavailable("Unable to get HA installation ID from core.uuid")

        # A session is needed for anything else
        if not client.has_session() and not await client.async_signup():
            if self.instance_id is not None:
                # A known identity never requires the network to be used.
                return self.instance_id
            raise IdentityUnavailable("Supabase authentication unavailable")

        # 2. New session, or no local instance (released, attached elsewhere,
        #    or forgotten by an earlier pass whose reclaim got no answer), +
        #    secret: reclaim keeps the same instance_id (a deleted row falls to
        #    register). Without a secret (first install) register directly.
        data: dict[str, Any] | None = None
        if (
            client.session_needs_attach or self.instance_id is None
        ) and self._recovery_secret:
            try:
                data = await client.reclaim_instance(
                    self.ha_installation_id, self._recovery_secret
                )
            except IdentityRefused:
                _LOGGER.info("Recovery secret refused, registering this installation")
            else:
                if data is None:
                    raise IdentityUnavailable("Supabase unavailable during reclaim")

        # 3. Register (rotates the secret when we already own the instance)
        if data is None:
            data = await client.register_instance(
                self.ha_installation_id,
                f"Home Assistant ({self.ha_installation_id[:8]})",
            )
            if data is None:
                raise IdentityUnavailable("Supabase unavailable during register")

        # Secret and instance_id in one write, before any other request:
        # nothing goes up with a secret that is not kept.
        if not await self._instance_store.async_save(
            data["instance_id"], self.ha_installation_id, data["recovery_secret"]
        ):
            raise IdentityUnavailable("Instance identity could not be saved locally")

        self._recovery_secret = data["recovery_secret"]
        client.session_needs_attach = False
        self.instance_id = data["instance_id"]
        self._instance_verified = True
        self.identity_state = IDENTITY_OK
        self.identity_reason = None
        _LOGGER.info(f"Cloud identity ready: instance {self.instance_id}")
        await self._async_daily_sign_of_life(data["instance_id"])
        return self.instance_id

    async def _async_daily_sign_of_life(self, instance_id: str) -> None:
        """
        Send the sign of life, at most once per local calendar day (TK-995).

        The day is reserved in the local store before the request leaves, and
        stays reserved whatever the answer: a day without a sign of life is
        accepted, a second one the same day is not. Must be called with the
        identity lock held, on an instance the cloud confirmed.

        Args:
            instance_id: The confirmed instance UUID
        """
        today = dt_util.now().date()
        day = today.isoformat()
        if self._last_seen_day is not None:
            try:
                days_ahead = (date.fromisoformat(self._last_seen_day) - today).days
            except (TypeError, ValueError):
                days_ahead = None
            # Ahead: a time zone change can bring the local day back. Further
            # ahead, the clock was wrong that day: it must not silence the next.
            if days_ahead is None or days_ahead > MAX_LAST_SEEN_DAYS_AHEAD:
                _LOGGER.warning(
                    "Stored day of the last sign of life ignored: "
                    f"{self._last_seen_day!r} is not a possible day on {day}"
                )
            elif days_ahead >= 0:
                return
        if not await self._instance_store.async_save_last_seen_day(day):
            _LOGGER.warning(
                "Sign of life not sent: its day could not be saved locally, "
                "retried at the next occasion"
            )
            return
        self._last_seen_day = day
        if not await self.supabase_client.update_instance_last_seen(instance_id, today):
            _LOGGER.warning(f"Sign of life of {day} not received, not sent again today")
