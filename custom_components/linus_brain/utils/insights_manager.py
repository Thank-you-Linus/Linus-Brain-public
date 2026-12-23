"""
Insights Manager for Linus Brain

This module manages AI-calculated insights that can be used by automations.
Insights are cached in memory, synced from Supabase on demand, and optionally
persisted in .storage/linus_brain.insights so a Home Assistant restart while
the cloud is unreachable still serves the last known insights.

Key responsibilities:
- Generic design: Works with ANY insight type without code changes
- Three-tier fallback: instance+area → global+area → global defaults
- Confidence scoring: Tracks how reliable each insight is
- Memory caching: Fast access without repeated API calls
- Local persistence: Raw insight rows saved through Home Assistant's Store
  after each successful cloud load, restored when the cloud is unavailable
- Staleness signal: loaded_from_cache / is_stale() tell whether the served
  insights come from disk rather than a fresh cloud load
- Async operations: Non-blocking I/O for Supabase communication

Usage Example:
    insights_manager = InsightsManager(supabase_client)
    await insights_manager.async_setup_store(hass)  # optional, enables persistence
    await insights_manager.async_load(instance_id)

    # Get insight with automatic fallback
    threshold = insights_manager.get_insight(
        area_id="salon",
        insight_type="dark_threshold_lux",
        default={"threshold": 200}
    )
"""

import asyncio
import logging
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.insights"


class InsightsManager:
    """
    Manages AI-calculated insights with caching and fallback logic.

    This class handles:
    - Loading insights from Supabase
    - Caching insights in memory for fast access
    - Fallback hierarchy: instance+area → global+area → global default
    - Confidence tracking for data quality assessment
    """

    def __init__(
        self,
        supabase_client: Any,
    ) -> None:
        """
        Initialize the insights manager.

        Args:
            supabase_client: SupabaseClient for API communication
        """
        self.supabase_client = supabase_client

        # Cache structure: {(instance_id, area_id, insight_type): insight_data}
        # insight_data = {
        #     "id": "uuid",
        #     "value": {...},  # JSONB data
        #     "confidence": 0.85,
        #     "metadata": {...},
        #     "source": "instance_area_specific" | "global_area_specific" | "global_default",
        #     "updated_at": "2025-10-27T23:30:00Z"
        # }
        self._cache: dict[tuple[str | None, str | None, str], dict[str, Any]] = {}

        # Track when insights were last loaded
        self._last_loaded: datetime | None = None

        # Optional local persistence, attached by async_setup_store().
        # Without a store the manager is memory-only (test/legacy mode).
        self._store: Store | None = None
        self._lock = asyncio.Lock()

        # True when the served insights were restored from disk and have not
        # been refreshed from the cloud since. Mirrored by is_stale().
        self.loaded_from_cache: bool = False

        _LOGGER.info("InsightsManager initialized")

    async def async_setup_store(self, hass: HomeAssistant) -> None:
        """
        Attach local persistence to this manager.

        Requires a real HomeAssistant instance: a Store built on a mock would
        silently persist nothing. Kept async so a future schema migration can
        be awaited here without changing callers.

        Args:
            hass: Home Assistant instance
        """
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)

    async def async_load(self, instance_id: str | None) -> bool:
        """
        Load all insights from Supabase into memory cache.

        This fetches:
        1. Instance-specific + area-specific insights
        2. Global + area-specific insights
        3. Global defaults (NULL + NULL)

        Args:
            instance_id: Current HA instance UUID

        Returns:
            True if successful, False otherwise
        """
        # Unknown instance: skip the cloud call entirely. Fetching with a None
        # instance_id would build a meaningless PostgREST filter, and the
        # existing cache must be preserved (cloud absent != cloud empty).
        if instance_id is None:
            _LOGGER.info("No instance identity known, skipping insights load")
            return False

        try:
            _LOGGER.debug(f"Loading insights for instance: {instance_id}")

            # Fetch all insights (instance-specific + global)
            insights = await self.supabase_client.fetch_area_insights(instance_id)

            if insights is None:
                _LOGGER.warning("Failed to fetch insights from Supabase")
                await self._async_restore_from_cache()
                return False

            # Build the replacement aside and swap it in: a failure while
            # populating must never leave the live cache half-built
            new_cache: dict[tuple[str | None, str | None, str], dict[str, Any]] = {}
            self._populate_cache(insights, new_cache)
            self._cache = new_cache

            self._last_loaded = dt_util.utcnow()
            self.loaded_from_cache = False

            if self._store is not None:
                await self._async_persist(insights)

            _LOGGER.info(
                f"Loaded {len(self._cache)} insights from Supabase "
                f"(instance-specific + global defaults)"
            )
            return True

        except Exception as err:
            _LOGGER.exception(f"Error loading insights: {err}")
            await self._async_restore_from_cache()
            return False

    def _populate_cache(
        self,
        insights: list[dict[str, Any]],
        target: dict[tuple[str | None, str | None, str], dict[str, Any]] | None = None,
    ) -> None:
        """
        Populate a cache from raw Supabase insight rows.

        Shared by the cloud load path and the disk restore path so both
        produce the same cache from the same payload.

        Args:
            insights: Raw insight rows as returned by fetch_area_insights
            target: Cache dict to fill (defaults to the live memory cache)
        """
        if target is None:
            target = self._cache
        for insight in insights:
            row_instance_id = insight.get("instance_id")
            area_id = insight.get("area_id")
            insight_type = insight.get("insight_type")

            if not insight_type:
                _LOGGER.warning(f"Skipping insight with missing type: {insight}")
                continue

            # Create cache key
            cache_key = (row_instance_id, area_id, insight_type)

            # Store in cache
            target[cache_key] = {
                "id": insight.get("id"),
                "value": insight.get("value", {}),
                "confidence": insight.get("confidence", 0.0),
                "metadata": insight.get("metadata", {}),
                "source": self._determine_source(row_instance_id, area_id),
                "updated_at": insight.get("updated_at"),
            }

    async def _async_persist(self, insights: list[dict[str, Any]]) -> None:
        """
        Persist raw insight rows to local storage.

        An empty list is a successful cloud answer and is persisted as such,
        so the disk is always at least as fresh as the memory cache.

        Args:
            insights: Raw insight rows as returned by fetch_area_insights
        """
        if self._store is None:
            return

        async with self._lock:
            try:
                await self._store.async_save(
                    {
                        "version": STORAGE_VERSION,
                        "insights": insights,
                        "saved_at": dt_util.utcnow().isoformat(),
                    }
                )
                _LOGGER.debug(f"Persisted {len(insights)} insights to local storage")
            except Exception as err:
                _LOGGER.error(f"Failed to persist insights to local storage: {err}")

    async def _async_restore_from_cache(self) -> bool:
        """
        Restore the memory cache from local storage.

        Only an empty memory cache is restored: insights already in memory are
        at least as fresh as the disk copy and are never overwritten. The cache
        is only replaced once a valid payload is in hand, so a missing,
        corrupted or unreadable store leaves it untouched.

        Returns:
            True if insights were restored from disk, False otherwise
        """
        if self._store is None:
            return False

        async with self._lock:
            try:
                data = await self._store.async_load()
            except Exception as err:
                _LOGGER.error(f"Failed to read insights from local storage: {err}")
                return False

        if not isinstance(data, dict):
            _LOGGER.info("No persisted insights found in local storage")
            return False

        insights = data.get("insights")
        if data.get("version") != STORAGE_VERSION or not isinstance(insights, list):
            _LOGGER.error("Ignoring invalid persisted insights payload")
            return False

        # Memory wins over disk: the disk copy is only a fallback for an empty
        # cache. Checked after the awaits, so a concurrent load is seen.
        if self._cache:
            _LOGGER.info(
                "Cloud unavailable, keeping in-memory insights over the local "
                "storage copy"
            )
            return False

        restored: dict[tuple[str | None, str | None, str], dict[str, Any]] = {}
        self._populate_cache(insights, restored)
        self._cache = restored
        self.loaded_from_cache = True

        saved_at = data.get("saved_at")
        parsed = dt_util.parse_datetime(saved_at) if isinstance(saved_at, str) else None
        self._last_loaded = parsed or dt_util.utcnow()

        _LOGGER.warning(
            f"Restored {len(self._cache)} insights from local storage "
            f"(saved at {self._last_loaded.isoformat()}), cloud unavailable"
        )
        return True

    def _determine_source(self, instance_id: str | None, area_id: str | None) -> str:
        """
        Determine the source type based on instance_id and area_id.

        Args:
            instance_id: Instance UUID (None = global)
            area_id: Area identifier (None = all areas)

        Returns:
            Source type string
        """
        if instance_id and area_id:
            return "instance_area_specific"
        elif area_id:
            return "global_area_specific"
        else:
            return "global_default"

    def get_insight(
        self,
        instance_id: str | None,
        area_id: str | None,
        insight_type: str,
        default: Any = None,
    ) -> dict[str, Any] | None:
        """
        Get an insight with automatic fallback logic.

        Lookup priority:
        1. Instance-specific + area-specific (highest priority)
        2. Global + area-specific (medium priority)
        3. Global default (lowest priority)
        4. Provided default value (fallback if nothing found)

        Args:
            instance_id: Current HA instance UUID
            area_id: Area identifier (e.g., "salon")
            insight_type: Type of insight (e.g., "dark_threshold_lux")
            default: Fallback value if insight not found

        Returns:
            Insight data dictionary or default value

        Example:
            >>> insight = manager.get_insight(instance_id, "salon", "dark_threshold_lux")
            >>> threshold = insight["value"]["threshold"]  # 200
            >>> confidence = insight["confidence"]  # 0.85
        """
        # Priority 1: Instance-specific + area-specific
        cache_key: tuple[str | None, str | None, str] = (
            instance_id,
            area_id,
            insight_type,
        )
        if cache_key in self._cache:
            _LOGGER.debug(
                f"Found instance+area specific insight: {area_id}/{insight_type}"
            )
            return self._cache[cache_key]

        # Priority 2: Global + area-specific
        cache_key = (None, area_id, insight_type)
        if cache_key in self._cache:
            _LOGGER.debug(
                f"Found global+area specific insight: {area_id}/{insight_type}"
            )
            return self._cache[cache_key]

        # Priority 3: Global default
        cache_key = (None, None, insight_type)
        if cache_key in self._cache:
            _LOGGER.debug(f"Found global default insight: {insight_type}")
            return self._cache[cache_key]

        # Fallback to provided default
        _LOGGER.debug(f"No insight found for {area_id}/{insight_type}, using default")
        return default

    def get_instance_insight(
        self, instance_id: str, area_id: str, insight_type: str
    ) -> dict[str, Any] | None:
        """
        The insight of this instance for this area, without any fallback.

        For a value learned from the household's own data (TK-956: the
        brightness margin of an area): a global insight of the same type
        never stands for it.
        """
        return self._cache.get((instance_id, area_id, insight_type))

    def get_all_insights_for_area(
        self, instance_id: str, area_id: str
    ) -> dict[str, dict[str, Any]]:
        """
        Get all insights for a specific area.

        Returns insights with fallback logic applied:
        - Instance+area specific takes priority
        - Falls back to global+area
        - Falls back to global defaults

        Args:
            instance_id: Current HA instance UUID
            area_id: Area identifier

        Returns:
            Dictionary mapping insight_type to insight data

        Example:
            >>> insights = manager.get_all_insights_for_area(instance_id, "salon")
            >>> {
            ...     "dark_threshold_lux": {"value": {...}, "confidence": 0.85, ...},
            ...     "dark_mode_brightness_pct": {"value": {...}, "confidence": 0.30, ...}
            ... }
        """
        result: dict[str, dict[str, Any]] = {}

        # Collect all insight types available
        all_insight_types = set()
        for _, _, insight_type in self._cache:
            all_insight_types.add(insight_type)

        # For each insight type, get the best match for this area
        for insight_type in all_insight_types:
            insight = self.get_insight(instance_id, area_id, insight_type)
            if insight:
                result[insight_type] = insight

        return result

    def get_all_insight_types(self) -> list[str]:
        """
        Get a list of all available insight types.

        Returns:
            List of insight type strings

        Example:
            >>> manager.get_all_insight_types()
            ['dark_threshold_lux', 'dark_mode_brightness_pct', ...]
        """
        insight_types = set()
        for _, _, insight_type in self._cache:
            insight_types.add(insight_type)
        return sorted(insight_types)

    def get_cache_stats(self) -> dict[str, Any]:
        """
        Get statistics about the insights cache.

        Returns:
            Dictionary with cache statistics

        Example:
            >>> manager.get_cache_stats()
            {
                "total_insights": 12,
                "instance_specific": 3,
                "global_area_specific": 0,
                "global_defaults": 6,
                "insight_types": 6,
                "last_loaded": "2025-10-27T23:30:00"
            }
        """
        instance_specific = 0
        global_area_specific = 0
        global_defaults = 0

        for instance_id, area_id, _ in self._cache:
            if instance_id and area_id:
                instance_specific += 1
            elif area_id:
                global_area_specific += 1
            else:
                global_defaults += 1

        return {
            "total_insights": len(self._cache),
            "instance_specific": instance_specific,
            "global_area_specific": global_area_specific,
            "global_defaults": global_defaults,
            "insight_types": len(self.get_all_insight_types()),
            "last_loaded": self._last_loaded.isoformat() if self._last_loaded else None,
        }

    async def async_reload(self, instance_id: str | None) -> bool:
        """
        Reload insights from Supabase.

        This is useful after:
        - AI has updated insights in the database
        - Manual sync button is pressed
        - Configuration changes

        Args:
            instance_id: Current HA instance UUID

        Returns:
            True if successful, False otherwise
        """
        _LOGGER.info("Reloading insights from Supabase")
        return await self.async_load(instance_id)

    def is_loaded(self) -> bool:
        """
        Check if insights have been loaded.

        Returns:
            True if insights have been loaded at least once
        """
        return self._last_loaded is not None

    def get_last_loaded(self) -> datetime | None:
        """
        Get the timestamp of when insights were last loaded.

        Returns:
            Datetime of last load, or None if never loaded
        """
        return self._last_loaded

    def is_stale(self) -> bool:
        """
        Check whether the served insights come from local storage.

        This is the stable public predicate consumed by cloud recovery;
        the loaded_from_cache attribute carries the same value and must
        never diverge from it.

        Returns:
            True if insights were restored from disk and not refreshed from
            the cloud since, False otherwise
        """
        return self.loaded_from_cache
