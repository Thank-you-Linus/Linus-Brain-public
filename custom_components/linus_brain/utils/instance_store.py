"""
Local storage for the cloud instance identity and its anonymous session.

Persists in .storage/linus_brain.instance:
- the instance identity (`instance_id` + `ha_installation_id`), so a Home
  Assistant restart does not require a cloud round-trip to recover it;
- the anonymous Supabase session of this home (`access_token`,
  `refresh_token`, `expires_at`, `user_id`);
- the recovery secret returned by register_instance / reclaim_instance, the
  only way to re-attach the instance to a new anonymous identity;
- the local day of the last sign of life (`last_seen_day`), written before the
  request leaves so that a day never sends it twice.

Key responsibilities:
- Persist everything through Home Assistant's Store helper (atomic writes)
- Keep the session and the secret even when no instance_id is known yet
- Read a version 1 file (identity only) as a valid, session-less identity
- Survive a corrupted or missing store by returning an empty identity
- Never raise, and never log a token nor the recovery secret
"""

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.instance"

IDENTITY_FIELDS = ("instance_id", "ha_installation_id", "recovery_secret")
SESSION_FIELDS = ("access_token", "refresh_token", "expires_at", "user_id")
HEARTBEAT_FIELDS = ("last_seen_day",)
ALL_FIELDS = IDENTITY_FIELDS + SESSION_FIELDS + HEARTBEAT_FIELDS


class InstanceStore:
    """
    Manages persistent local storage for the cloud instance identity.

    Uses Home Assistant's Store helper for atomic writes and corruption handling.
    Storage location: .storage/linus_brain.instance
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """
        Initialize instance storage.

        Args:
            hass: Home Assistant instance
        """
        self.hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._lock = asyncio.Lock()
        self._identity: dict[str, Any] = {}

    async def async_load(self) -> dict[str, Any]:
        """
        Load the persisted identity and session from storage.

        Returns:
            Dictionary holding the known fields among ALL_FIELDS (every field
            is optional, a version 1 file only has the identity), or {} if
            nothing is persisted or the store could not be read
        """
        async with self._lock:
            try:
                data = await self._store.async_load()
            except Exception as err:
                _LOGGER.warning(f"Failed to load instance identity from storage: {err}")
                self._identity = {}
                return dict(self._identity)

            if not isinstance(data, dict):
                _LOGGER.info("No persisted instance identity found in storage")
                self._identity = {}
                return dict(self._identity)

            self._identity = {
                field: data[field] for field in ALL_FIELDS if data.get(field)
            }
            if self._identity.get("instance_id"):
                _LOGGER.info(
                    f"Loaded persisted instance identity: {self._identity['instance_id']}"
                )
            else:
                _LOGGER.info("Persisted instance identity has no instance_id")

            return dict(self._identity)

    async def _async_write(self, updates: dict[str, Any]) -> bool:
        """
        Merge updates into the known fields and persist them in one write.

        A None value removes the field. Must be called with the lock held.

        Args:
            updates: Fields to set (or remove when None)

        Returns:
            True if the merged record was persisted, False otherwise (the
            in-memory record is left unchanged in that case)
        """
        merged = dict(self._identity)
        for field, value in updates.items():
            if value is None:
                merged.pop(field, None)
            else:
                merged[field] = value

        try:
            await self._store.async_save({"version": STORAGE_VERSION, **merged})
        except Exception as err:
            _LOGGER.warning(f"Failed to save instance identity to storage: {err}")
            return False

        self._identity = merged
        return True

    async def async_save(
        self,
        instance_id: str,
        ha_installation_id: str | None,
        recovery_secret: str | None = None,
    ) -> bool:
        """
        Persist the instance identity, with its recovery secret, in one write.

        The secret is rotated by every register / reclaim: the new one
        replaces the old one, which is worthless from then on. When no secret
        is given the stored one is kept.

        Args:
            instance_id: Cloud instance UUID
            ha_installation_id: HA installation fingerprint (core.uuid)
            recovery_secret: Secret returned by register / reclaim, if any

        Returns:
            True if the identity was persisted, False otherwise
        """
        async with self._lock:
            if not instance_id:
                _LOGGER.warning("Refusing to persist an empty instance_id")
                return False

            updates: dict[str, Any] = {
                "instance_id": instance_id,
                "ha_installation_id": ha_installation_id,
            }
            if recovery_secret:
                updates["recovery_secret"] = recovery_secret

            saved = await self._async_write(updates)
            if saved:
                _LOGGER.debug(f"Saved instance identity to storage: {instance_id}")
            return saved

    async def async_forget_instance(self) -> bool:
        """
        Drop the stored instance_id (the cloud no longer attaches it to us).

        The session and the recovery secret are kept.

        Returns:
            True if the change was persisted, False otherwise
        """
        async with self._lock:
            return await self._async_write({"instance_id": None})

    async def async_save_last_seen_day(self, day: str) -> bool:
        """
        Persist the local day whose sign of life is about to be sent.

        The day is read back: Home Assistant's Store logs a write error (disk
        full, read-only folder) without raising it. Only the day is checked
        this way: a rotated recovery secret stays in memory after such an
        error, so that the next write still persists it.

        Args:
            day: Local calendar day, ISO format (YYYY-MM-DD)

        Returns:
            True if the day is in the store, False otherwise
        """
        async with self._lock:
            previous = self._identity
            if not await self._async_write({"last_seen_day": day}):
                return False
            try:
                stored = await self._store.async_load()
            except Exception as err:
                _LOGGER.warning(f"Failed to read back the sign of life day: {err}")
                stored = None
            if isinstance(stored, dict) and stored.get("last_seen_day") == day:
                return True
            self._identity = previous
            return False

    async def async_save_session(self, session: dict[str, Any] | None) -> bool:
        """
        Persist the anonymous session, or remove it when None.

        Args:
            session: Dictionary with the SESSION_FIELDS, or None

        Returns:
            True if the session was persisted, False otherwise
        """
        async with self._lock:
            updates = {field: (session or {}).get(field) for field in SESSION_FIELDS}
            return await self._async_write(updates)
