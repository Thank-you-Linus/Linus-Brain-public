"""
Unit tests for AppStorage.

Tests the 3-tier storage architecture:
- Local cache loading/saving
- Cloud sync with timeout handling
- Hardcoded fallback loading
- Data management (activities, apps, assignments)

Note sur `is_fallback` (contrat pose par 99bce8f, 2025-11-24) : l'architecture
est a trois niveaux — cloud (verite), cache .storage (degradation), const.py
(peuplement du cache uniquement, PRIORITE 3). `is_fallback` vaut True des
qu'une partie des donnees a du etre peuplee depuis const.py, y compris quand
le cloud a repondu normalement mais a vide : le drapeau dit « cette instance
n'a jamais recu ces donnees du cloud ». Les assertions ci-dessous suivent ce
contrat ; elles suivaient auparavant la lecture que ce meme commit qualifie
de « misunderstanding » (const.py comme repli d'execution).
"""

import asyncio
import copy
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from ..const import DEFAULT_ACTIVITY_TYPES, DEFAULT_AUTOLIGHT_APP
from ..utils.app_storage import STORAGE_KEY, STORAGE_VERSION, AppStorage


@pytest.fixture
def temp_storage_dir(tmp_path):
    """Create temporary storage directory."""
    storage_dir = tmp_path / ".storage"
    storage_dir.mkdir()
    return storage_dir


@pytest.fixture
def mock_hass_with_storage(temp_storage_dir):
    """Mock Home Assistant with temporary storage."""
    hass = MagicMock()
    hass.config.path.return_value = str(temp_storage_dir / STORAGE_KEY)

    # Mock async_add_executor_job to execute functions directly
    async def mock_executor_job(func, *args):
        return func(*args)

    hass.async_add_executor_job = mock_executor_job
    return hass


@pytest.fixture
def app_storage(mock_hass_with_storage, temp_storage_dir):
    """Create AppStorage instance with temp directory."""
    return AppStorage(mock_hass_with_storage, temp_storage_dir)


@pytest.fixture
def mock_supabase():
    """
    Mock Supabase client - reachable cloud, answering with zero row.

    {} / [] mean "the cloud answered 200 with no data"; None is reserved for
    "Supabase unavailable". Keep the default at {} so a test that does not
    explicitly simulate an outage stays in the "cloud reachable" scenario.
    """
    client = MagicMock()
    client.fetch_app_with_actions = AsyncMock(return_value={})
    client.fetch_activity_types = AsyncMock(return_value={})
    return client


class TestAppStorageInitialization:
    """Test AppStorage initialization."""

    def test_init_creates_default_data(self, app_storage):
        """Test that initialization creates empty data structure."""
        assert app_storage._data["version"] == STORAGE_VERSION
        assert app_storage._data["activities"] == {}
        assert app_storage._data["apps"] == {}
        assert app_storage._data["assignments"] == {}
        assert app_storage._data["synced_at"] is None
        assert app_storage._data["is_fallback"] is False

    def test_is_empty_returns_true_for_new_instance(self, app_storage):
        """Test that new instance is considered empty."""
        assert app_storage.is_empty() is True

    def test_is_empty_returns_false_with_data(self, app_storage):
        """Test that instance with data is not empty."""
        app_storage._data["activities"] = {"presence": {}}
        assert app_storage.is_empty() is False


class TestAppStorageLocalCache:
    """Test local cache loading and saving."""

    @pytest.mark.asyncio
    async def test_async_load_nonexistent_file(self, app_storage):
        """Test loading when no cache file exists."""
        data = await app_storage.async_load()
        assert data["version"] == STORAGE_VERSION
        assert data["activities"] == {}

    @pytest.mark.asyncio
    async def test_async_save_creates_file(self, app_storage, temp_storage_dir):
        """Test that save creates cache file."""
        app_storage._data["activities"] = {"movement": {"name": "Movement"}}

        result = await app_storage.async_save()
        assert result is True

        cache_file = temp_storage_dir / STORAGE_KEY
        assert cache_file.exists()

    @pytest.mark.asyncio
    async def test_async_save_and_load_roundtrip(self, app_storage):
        """Test save/load roundtrip preserves data."""
        test_data = {
            "version": STORAGE_VERSION,
            "activities": {"movement": {"name": "Movement"}},
            "apps": {"autolight": {"version": "1.0"}},
            "assignments": {"kitchen": {"app_id": "autolight"}},
            "synced_at": "2025-01-01T12:00:00",
            "is_fallback": False,
        }

        app_storage._data = test_data
        await app_storage.async_save()

        new_storage = AppStorage(app_storage.hass, app_storage.storage_dir)
        loaded_data = await new_storage.async_load()

        assert loaded_data["activities"] == test_data["activities"]
        assert loaded_data["apps"] == test_data["apps"]
        assert loaded_data["assignments"] == test_data["assignments"]

    @pytest.mark.asyncio
    async def test_async_load_version_mismatch(self, app_storage, temp_storage_dir):
        """Test that version mismatch rejects cached data."""
        cache_file = temp_storage_dir / STORAGE_KEY

        with open(cache_file, "w") as f:
            json.dump({"version": 999, "activities": {"old": "data"}}, f)

        data = await app_storage.async_load()
        assert data["version"] == STORAGE_VERSION
        assert "old" not in data.get("activities", {})


class TestAppStorageFallback:
    """Test hardcoded fallback loading."""

    def test_load_hardcoded_fallback_sets_data(self, app_storage):
        """Test that fallback loads default activities and app."""
        app_storage.load_hardcoded_fallback()

        assert app_storage._data["activities"] == DEFAULT_ACTIVITY_TYPES
        assert "automatic_lighting" in app_storage._data["apps"]
        assert app_storage._data["apps"]["automatic_lighting"] == DEFAULT_AUTOLIGHT_APP
        assert app_storage._data["is_fallback"] is True

    def test_load_hardcoded_fallback_marks_as_fallback(self, app_storage):
        """Test that fallback data is marked correctly."""
        app_storage.load_hardcoded_fallback()
        assert app_storage.is_fallback_data() is True

    def test_fallback_has_expected_structure(self, app_storage):
        """Test that fallback data has required keys."""
        app_storage.load_hardcoded_fallback()

        assert "empty" in app_storage._data["activities"]
        assert "movement" in app_storage._data["activities"]
        assert "occupied" in app_storage._data["activities"]
        assert len(app_storage._data["apps"]) == 1


class TestAppStorageCloudSync:
    """Test cloud synchronization."""

    @pytest.mark.asyncio
    async def test_async_sync_from_cloud_success(self, app_storage, mock_supabase):
        """Test successful cloud sync - activities are LOCAL, apps from cloud."""
        mock_supabase.fetch_app_with_actions.return_value = {
            "id": "automatic_lighting",
            "name": "Automatic Lighting",
            "activity_actions": {
                "movement": {"conditions": [], "actions": []},
                "inactive": {"conditions": [], "actions": []},
            },
        }

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is True
        # All activities come from local const.py (4 system activities)
        assert (
            len(app_storage._data["activities"]) == 4
        )  # movement, inactive, empty, occupied
        assert len(app_storage._data["apps"]) == 1
        # No assignment in storage before the sync, none created by it
        assert len(app_storage._data["assignments"]) == 0
        assert app_storage._data["is_fallback"] is True  # activites depuis const.py

        # Verify system activities exist (loaded from local)
        assert "movement" in app_storage._data["activities"]
        assert "inactive" in app_storage._data["activities"]
        assert "empty" in app_storage._data["activities"]
        assert "occupied" in app_storage._data["activities"]

    @pytest.mark.asyncio
    async def test_async_sync_keeps_local_assignments(self, app_storage, mock_supabase):
        """Test cloud sync - the local assignments are kept (TK-930)."""
        app_storage._data["activities"] = {"movement": {}}
        app_storage._data["apps"] = {"autolight": {}}
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}

        # Cloud reachable, app absent from cloud
        mock_supabase.fetch_app_with_actions.return_value = {}

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is True
        # Assignments are local only: a sync never drops them (TK-930)
        assert app_storage._data["assignments"] == {"kitchen": {"app_id": "autolight"}}
        assert app_storage.is_fallback_data() is True  # app depuis const.py
        # PRIORITE 2 : le cache existant est preserve quand le cloud est vide.
        # const.py ne peuple que si cache ET cloud sont vides — ce n'est pas le
        # cas ici, l'activite mise en cache par le test survit donc a la synchro.
        assert len(app_storage._data["activities"]) == 1
        # automatic_lighting injected as fallback when not in cloud
        assert len(app_storage._data["apps"]) == 1
        assert "automatic_lighting" in app_storage._data["apps"]

    @pytest.mark.asyncio
    async def test_async_sync_no_assignments_no_local_data(
        self, app_storage, mock_supabase
    ):
        """Test cloud sync with no local data - activities from local const.py."""
        # Cloud reachable, app absent from cloud
        mock_supabase.fetch_app_with_actions.return_value = {}

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is True
        assert (
            app_storage.is_fallback_data() is True
        )  # activites ET app depuis const.py
        # Activities loaded from local const.py (4 system activities)
        assert len(app_storage._data["activities"]) == 4
        # automatic_lighting injected as fallback
        assert len(app_storage._data["apps"]) == 1
        assert len(app_storage._data["assignments"]) == 0

    @pytest.mark.asyncio
    async def test_async_sync_timeout_with_empty_storage(
        self, app_storage, mock_supabase
    ):
        """Test that timeout loads fallback when storage is empty."""

        async def slow_fetch(*args, **kwargs):
            await asyncio.sleep(15)
            return {}

        mock_supabase.fetch_app_with_actions.side_effect = slow_fetch

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage.is_fallback_data() is True

    @pytest.mark.asyncio
    async def test_async_sync_exception_loads_fallback(
        self, app_storage, mock_supabase, temp_storage_dir
    ):
        """Test that exceptions load fallback and keep the local assignments."""
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}
        mock_supabase.fetch_app_with_actions.side_effect = Exception("Network error")

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage.is_fallback_data() is True
        assert app_storage._data["assignments"] == {"kitchen": {"app_id": "autolight"}}
        on_disk = json.loads((temp_storage_dir / STORAGE_KEY).read_text())
        assert on_disk["assignments"] == {"kitchen": {"app_id": "autolight"}}

    async def test_async_sync_activities_exception_keeps_assignments(
        self, app_storage, mock_supabase, temp_storage_dir
    ):
        """Only fetch_activity_types raises: the local assignments are kept."""
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}
        mock_supabase.fetch_activity_types.side_effect = Exception("Network error")

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage._data["assignments"] == {"kitchen": {"app_id": "autolight"}}
        on_disk = json.loads((temp_storage_dir / STORAGE_KEY).read_text())
        assert on_disk["assignments"] == {"kitchen": {"app_id": "autolight"}}

    async def test_async_sync_keeps_the_same_assignments_object(
        self, app_storage, mock_supabase
    ):
        """The rule engine's reference stays the storage's dict after a sync."""
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}
        before = app_storage.get_assignments()

        await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert app_storage.get_assignments() is before
        app_storage.set_assignment("bedroom", {"app_id": "autolight"})
        assert "bedroom" in before

    def test_get_assignments_returns_the_stored_dict(self, app_storage):
        """get_assignments hands out the stored dict, created if missing."""
        del app_storage._data["assignments"]

        assignments = app_storage.get_assignments()
        assignments["kitchen"] = {"app_id": "autolight"}

        assert app_storage.get_assignment("kitchen") == {"app_id": "autolight"}

    @pytest.mark.parametrize("marker", [True, False])
    async def test_async_sync_keeps_the_initialized_marker(
        self, app_storage, mock_supabase, temp_storage_dir, marker
    ):
        """The assignments_initialized marker survives a sync, on disk too."""
        app_storage._data["assignments_initialized"] = marker

        await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert app_storage.is_assignments_initialized() is marker
        on_disk = json.loads((temp_storage_dir / STORAGE_KEY).read_text())
        assert on_disk["assignments_initialized"] is marker


class TestAppStorageLoadState:
    """async_load records the state of the file before any sync (TK-930)."""

    def _write(self, temp_storage_dir, content) -> None:
        text = content if isinstance(content, str) else json.dumps(content)
        (temp_storage_dir / STORAGE_KEY).write_text(text)

    def _cache(self, **extra):
        return {
            "version": STORAGE_VERSION,
            "activities": {"movement": {}},
            "apps": {"automatic_lighting": {}},
            "assignments": {},
            "synced_at": None,
            "is_fallback": False,
            **extra,
        }

    def test_missing_before_any_load(self, app_storage):
        """A fresh instance has no file read yet."""
        assert app_storage.load_state == "missing"
        assert app_storage.is_assignments_initialized() is False

    async def test_missing_without_file(self, app_storage):
        """No storage file: missing."""
        await app_storage.async_load()
        assert app_storage.load_state == "missing"

    async def test_loaded(self, app_storage, temp_storage_dir):
        """A valid file: loaded, marker read as written."""
        self._write(temp_storage_dir, self._cache(assignments_initialized=True))

        await app_storage.async_load()

        assert app_storage.load_state == "loaded"
        assert app_storage.is_assignments_initialized() is True

    async def test_loaded_empty_without_marker(self, app_storage, temp_storage_dir):
        """A valid file without assignment nor marker: not initialized."""
        self._write(temp_storage_dir, self._cache())

        await app_storage.async_load()

        assert app_storage.load_state == "loaded"
        assert app_storage.is_assignments_initialized() is False

    async def test_marker_migrated_when_assignments_exist(
        self, app_storage, temp_storage_dir
    ):
        """A file written before the marker, with assignments: marker set."""
        self._write(
            temp_storage_dir,
            self._cache(assignments={"kitchen": {"app_id": "automatic_lighting"}}),
        )

        await app_storage.async_load()

        assert app_storage.load_state == "loaded"
        assert app_storage.is_assignments_initialized() is True

    async def test_unreadable_corrupt_json(self, app_storage, temp_storage_dir):
        """Corrupt JSON: unreadable."""
        self._write(temp_storage_dir, "{not json")

        await app_storage.async_load()

        assert app_storage.load_state == "unreadable"
        assert app_storage.get_assignments() == {}

    async def test_unreadable_not_a_dict(self, app_storage, temp_storage_dir):
        """A JSON document that is not an object: unreadable."""
        self._write(temp_storage_dir, "[1, 2]")

        await app_storage.async_load()

        assert app_storage.load_state == "unreadable"
        assert app_storage.get_assignments() == {}

    async def test_unreadable_version_mismatch(self, app_storage, temp_storage_dir):
        """Another storage version: unreadable."""
        self._write(temp_storage_dir, self._cache(version=STORAGE_VERSION + 1))

        await app_storage.async_load()

        assert app_storage.load_state == "unreadable"

    async def test_unreadable_assignments_not_a_dict(
        self, app_storage, temp_storage_dir
    ):
        """Assignments that are not a dict: unreadable, normalised to {}."""
        self._write(
            temp_storage_dir,
            self._cache(assignments=["kitchen"], assignments_initialized=True),
        )

        await app_storage.async_load()

        assert app_storage.load_state == "unreadable"
        assert app_storage._data["assignments"] == {}


class TestAppStorageDataAccess:
    """Test data access methods."""

    def test_get_activities(self, app_storage):
        """Test getting all activities."""
        app_storage._data["activities"] = {"presence": {"name": "Presence"}}
        activities = app_storage.get_activities()
        assert "presence" in activities

    def test_get_activity(self, app_storage):
        """Test getting specific activity."""
        app_storage._data["activities"] = {"presence": {"name": "Presence"}}
        activity = app_storage.get_activity("presence")
        assert activity == {"name": "Presence"}

    def test_get_activity_nonexistent(self, app_storage):
        """Test getting nonexistent activity returns None."""
        activity = app_storage.get_activity("nonexistent")
        assert activity is None

    def test_get_apps(self, app_storage):
        """Test getting all apps."""
        app_storage._data["apps"] = {"autolight": {"version": "1.0"}}
        apps = app_storage.get_apps()
        assert "autolight" in apps

    def test_get_app(self, app_storage):
        """Test getting specific app."""
        app_storage._data["apps"] = {"autolight": {"version": "1.0"}}
        app = app_storage.get_app("autolight")
        assert app == {"version": "1.0"}

    def test_get_assignments(self, app_storage):
        """Test getting all assignments."""
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}
        assignments = app_storage.get_assignments()
        assert "kitchen" in assignments

    def test_get_assignment(self, app_storage):
        """Test getting specific assignment."""
        app_storage._data["assignments"] = {"kitchen": {"app_id": "autolight"}}
        assignment = app_storage.get_assignment("kitchen")
        assert assignment == {"app_id": "autolight"}


class TestAppStorageDataManagement:
    """Test data modification methods."""

    def test_set_activity(self, app_storage):
        """Test setting activity data."""
        app_storage.set_activity("presence", {"name": "Presence"})
        assert app_storage.get_activity("presence") == {"name": "Presence"}

    def test_set_app(self, app_storage):
        """Test setting app data."""
        app_storage.set_app("autolight", {"version": "1.0"})
        assert app_storage.get_app("autolight") == {"version": "1.0"}

    def test_set_assignment(self, app_storage):
        """Test setting assignment data."""
        app_storage.set_assignment("kitchen", {"app_id": "autolight"})
        assert app_storage.get_assignment("kitchen") == {"app_id": "autolight"}

    def test_remove_assignment(self, app_storage):
        """Test removing assignment."""
        app_storage.set_assignment("kitchen", {"app_id": "autolight"})
        result = app_storage.remove_assignment("kitchen")
        assert result is True
        assert app_storage.get_assignment("kitchen") is None

    def test_remove_nonexistent_assignment(self, app_storage):
        """Test removing nonexistent assignment returns False."""
        result = app_storage.remove_assignment("nonexistent")
        assert result is False


class TestAppStorageInitialize:
    """Test full initialization sequence."""

    @pytest.mark.asyncio
    async def test_async_initialize_cloud_success(self, app_storage, mock_supabase):
        """Test initialization with successful cloud sync."""
        mock_supabase.fetch_app_with_actions.return_value = {
            "id": "autolight",
            "activity_actions": {"presence": {}},
        }
        mock_supabase.fetch_activity_types.return_value = {
            "presence": {"name": "Presence"}
        }

        data = await app_storage.async_initialize(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert len(data["apps"]) == 1
        assert data["is_fallback"] is False

    @pytest.mark.asyncio
    async def test_async_initialize_cloud_fail_uses_fallback(
        self, app_storage, mock_supabase
    ):
        """Test initialization falls back when cloud fails."""
        # Mock the actual method that's called during cloud sync
        mock_supabase.fetch_app_with_actions.side_effect = Exception("Network error")

        data = await app_storage.async_initialize(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert data["is_fallback"] is True
        assert (
            len(data["activities"]) == 4
        )  # Fallback loads from const.py (4 activities: movement, inactive, occupied, empty)
        assert "automatic_lighting" in data["apps"]

    @pytest.mark.asyncio
    async def test_async_initialize_with_cached_data(
        self, app_storage, mock_supabase, temp_storage_dir
    ):
        """Test initialization with cached data: an empty cloud sync preserves it."""
        cache_file = temp_storage_dir / STORAGE_KEY

        with open(cache_file, "w") as f:
            json.dump(
                {
                    "version": STORAGE_VERSION,
                    "activities": {"movement": {"name": "Cached"}},
                    "apps": {"autolight": {"version": "1.0"}},
                    "assignments": {"kitchen": {"app_id": "autolight"}},
                    "synced_at": None,
                    "is_fallback": False,
                },
                f,
            )

        data = await app_storage.async_initialize(
            mock_supabase, "test-instance", ["kitchen"]
        )

        # Cloud sync keeps the local assignments (TK-930)
        assert (
            data["is_fallback"] is True
        )  # activites systeme injectees depuis const.py
        assert data["assignments"] == {"kitchen": {"app_id": "autolight"}}
        # System activities (movement, inactive, occupied, empty) always present
        # Le cache .storage ecrit par ce test ne porte qu'une activite ; le cloud
        # ayant repondu a vide, la PRIORITE 2 le preserve tel quel au lieu de le
        # remplacer par les quatre activites systeme de const.py.
        assert len(data["activities"]) == 1
        assert "movement" in data["activities"]
        assert "inactive" not in data["activities"]
        assert "occupied" not in data["activities"]
        assert "empty" not in data["activities"]

    @pytest.mark.asyncio
    async def test_empty_cloud_sync_accepts_empty_state(
        self, app_storage, mock_supabase
    ):
        """Test that empty cloud sync is accepted as valid state with system activities injected."""
        # Mock empty cloud response (no apps, no activities)
        mock_supabase.fetch_app_with_actions.return_value = {}
        mock_supabase.fetch_activity_types.return_value = {}

        # Perform cloud sync - should accept empty state without loading fallback
        success = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert success is True
        assert app_storage.is_fallback_data() is True  # cloud vide -> const.py

        # The key assertion: synced_at should be set (cloud sync succeeded)
        sync_time = app_storage.get_sync_time()
        assert sync_time is not None, "Sync time should be set when cloud sync succeeds"

        # Verify system activities are injected (movement, inactive, occupied, empty)
        activities = app_storage.get_activities()
        assert len(activities) == 4  # System activities always injected
        assert "movement" in activities
        assert "inactive" in activities
        assert "occupied" in activities
        assert "empty" in activities

        # Verify automatic_lighting was injected as fallback when cloud had none
        apps = app_storage.get_apps()
        assert len(apps) == 1
        assert "automatic_lighting" in apps
        assignments = app_storage.get_assignments()
        assert len(assignments) == 0


class TestAppStorageDefensiveFallbacks:
    """Test defensive fallback system for critical system apps and activities."""

    def test_get_app_automatic_lighting_missing_injects_fallback(self, app_storage):
        """Test that get_app() auto-injects automatic_lighting if missing."""
        # Storage is empty, no automatic_lighting app
        # But get_app should auto-inject and return it
        app = app_storage.get_app("automatic_lighting")

        # Should have auto-injected the fallback
        assert app is not None
        assert app["app_id"] == "automatic_lighting"
        assert "activity_actions" in app

        # Verify it was persisted to storage
        stored_app = app_storage._data["apps"].get("automatic_lighting")
        assert stored_app is not None
        assert stored_app == app

    def test_get_app_automatic_lighting_exists(self, app_storage):
        """Test that get_app() returns existing automatic_lighting without fallback."""
        custom_app = {
            "app_id": "automatic_lighting",
            "app_name": "Custom AutoLight",
            "activity_actions": {"movement": {}},
        }
        app_storage.set_app("automatic_lighting", custom_app)

        app = app_storage.get_app("automatic_lighting")
        assert app == custom_app
        assert app["app_name"] == "Custom AutoLight"

    def test_get_app_other_app_missing_returns_none(self, app_storage):
        """Test that other apps return None if missing (no fallback)."""
        app = app_storage.get_app("some_other_app")
        assert app is None

    def test_get_activity_movement_missing_injects_fallback(self, app_storage):
        """Test that get_activity() auto-injects movement if missing."""
        activity = app_storage.get_activity("movement")
        assert activity is not None
        assert activity["activity_id"] == "movement"
        assert activity["is_system"] is True

    def test_get_activity_inactive_missing_injects_fallback(self, app_storage):
        """Test that get_activity() auto-injects inactive if missing."""
        activity = app_storage.get_activity("inactive")
        assert activity is not None
        assert activity["activity_id"] == "inactive"
        assert activity["is_transition_state"] is True

    def test_get_activity_empty_missing_injects_fallback(self, app_storage):
        """Test that get_activity() auto-injects empty if missing."""
        activity = app_storage.get_activity("empty")
        assert activity is not None
        assert activity["activity_id"] == "empty"
        assert activity["is_system"] is True

    def test_get_activity_other_activity_missing_returns_none(self, app_storage):
        """Test that non-system activities return None if missing (no fallback)."""
        activity = app_storage.get_activity("watching_tv")
        assert activity is None

    def test_get_activity_existing_not_replaced(self, app_storage):
        """Test that existing activities are not replaced with fallback."""
        custom_activity = {
            "activity_id": "movement",
            "activity_name": "Custom Movement",
            "timeout_seconds": 999,
        }
        app_storage.set_activity("movement", custom_activity)

        activity = app_storage.get_activity("movement")
        assert activity == custom_activity
        assert activity["timeout_seconds"] == 999

    @pytest.mark.asyncio
    async def test_cloud_sync_missing_automatic_lighting_injects_fallback(
        self, app_storage, mock_supabase
    ):
        """Test that cloud sync injects automatic_lighting fallback when not in cloud."""
        # Mock cloud reachable but returning no app (automatic_lighting missing)
        mock_supabase.fetch_app_with_actions.return_value = {}
        mock_supabase.fetch_activity_types.return_value = {
            "movement": {"activity_id": "movement"},
            "inactive": {"activity_id": "inactive"},
            "empty": {"activity_id": "empty"},
        }

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is True

        # Verify automatic_lighting was injected as fallback
        app = app_storage.get_app("automatic_lighting")
        assert app is not None
        assert app["app_id"] == "automatic_lighting"

        # Verify assignments are empty (managed locally by switches, not from cloud)
        assignment = app_storage.get_assignment("kitchen")
        assert assignment is None  # Assignments not fetched from cloud anymore

    @pytest.mark.asyncio
    async def test_cloud_unavailable_activities_preserves_cache(
        self, app_storage, mock_supabase
    ):
        """Test that an unavailable cloud (None) leaves the cache untouched."""
        app_storage._data["activities"] = {"movement": {"activity_id": "movement"}}
        app_storage._data["apps"] = {"automatic_lighting": {"app_id": "cached"}}
        app_storage._data["assignments"] = {"kitchen": {"app_id": "automatic_lighting"}}
        app_storage._data["synced_at"] = "2025-01-01T00:00:00+00:00"
        app_storage._data["is_fallback"] = False

        sync_time_before = app_storage.get_sync_time()

        # None = Supabase unavailable (503), NOT "cloud has no activity"
        mock_supabase.fetch_activity_types.return_value = None

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage.is_fallback_data() is False
        assert app_storage.get_sync_time() == sync_time_before
        assert app_storage.get_activities() == {"movement": {"activity_id": "movement"}}
        assert app_storage.get_apps() == {"automatic_lighting": {"app_id": "cached"}}
        # Assignments must survive too - rule_engine reads them
        assert app_storage.get_assignments() == {
            "kitchen": {"app_id": "automatic_lighting"}
        }

    @pytest.mark.asyncio
    async def test_cloud_unavailable_app_preserves_cache(
        self, app_storage, mock_supabase
    ):
        """Test that an unavailable app fetch (None) leaves the cache untouched."""
        app_storage._data["activities"] = {"movement": {"activity_id": "movement"}}
        app_storage._data["apps"] = {"automatic_lighting": {"app_id": "cached"}}
        app_storage._data["synced_at"] = "2025-01-01T00:00:00+00:00"
        app_storage._data["is_fallback"] = False

        sync_time_before = app_storage.get_sync_time()

        mock_supabase.fetch_activity_types.return_value = {
            "movement": {"activity_id": "movement"}
        }
        # 503 on the app fetch only
        mock_supabase.fetch_app_with_actions.return_value = None

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage.is_fallback_data() is False
        assert app_storage.get_sync_time() == sync_time_before
        assert app_storage.get_apps() == {"automatic_lighting": {"app_id": "cached"}}

    @pytest.mark.asyncio
    async def test_cloud_unavailable_without_cache_loads_fallback(
        self, app_storage, mock_supabase
    ):
        """Test that an unavailable cloud with an empty cache loads const.py."""
        mock_supabase.fetch_activity_types.return_value = None
        mock_supabase.fetch_app_with_actions.return_value = None

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is False
        assert app_storage.is_fallback_data() is True
        assert len(app_storage.get_activities()) == len(DEFAULT_ACTIVITY_TYPES)
        assert "automatic_lighting" in app_storage.get_apps()

    @pytest.mark.asyncio
    async def test_cloud_sync_missing_system_activities_injects_fallback(
        self, app_storage, mock_supabase
    ):
        """Test that cloud sync injects system activities if missing."""
        # Mock cloud returning an app but missing system activities
        mock_supabase.fetch_app_with_actions.return_value = DEFAULT_AUTOLIGHT_APP
        # Only return one activity, others missing
        mock_supabase.fetch_activity_types.return_value = {
            "movement": {"activity_id": "movement"}
        }

        result = await app_storage.async_sync_from_cloud(
            mock_supabase, "test-instance", ["kitchen"]
        )

        assert result is True

        # Verify all system activities exist (should be injected)
        movement = app_storage.get_activity("movement")
        inactive = app_storage.get_activity("inactive")
        empty = app_storage.get_activity("empty")

        assert movement is not None
        assert inactive is not None
        assert empty is not None


# The automatic_lighting app of const.py as shipped in v0.4.0 and 0.5.0, frozen
# (git show 0.5.0:custom_components/linus_brain/const.py): a cache filled from it
# must gain occupied (#46), whatever later edits do to DEFAULT_AUTOLIGHT_APP.
AUTOLIGHT_APP_0_5_0 = {
    "app_id": "automatic_lighting",
    "app_name": "Automatic Lighting",
    "description": "Turn lights on when movement detected in dark conditions, turn off when empty",
    "required_domains": ["light"],
    "recommended_sensors": ["motion", "illuminance"],
    "created_by": "system",
    "activity_actions": {
        "movement": {
            "activity_id": "movement",
            "conditions": [
                {
                    "condition": "area_state",
                    "area_id": "current",
                    "attribute": "is_dark",
                    "description": "Area is dark (lux < 20 OR sun < 3°)",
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
        "inactive": {
            "activity_id": "inactive",
            "conditions": [
                {
                    "condition": "area_state",
                    "area_id": "current",
                    "attribute": "is_dark",
                    "description": "Area is dark (lux < 20 OR sun < 3°)",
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


class TestCachedAutolightGetsOccupied:
    """Issue #46: a cache filled from const.py before the fix gains occupied."""

    @staticmethod
    def _write_cache(temp_storage_dir, app):
        with open(temp_storage_dir / STORAGE_KEY, "w") as f:
            json.dump(
                {
                    "version": STORAGE_VERSION,
                    "activities": DEFAULT_ACTIVITY_TYPES,
                    "apps": {"automatic_lighting": app},
                    "assignments": {},
                    "synced_at": None,
                    "is_fallback": True,
                },
                f,
            )

    @staticmethod
    def _app_before_46():
        app = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
        del app["activity_actions"]["occupied"]
        return app

    @pytest.mark.parametrize(
        "cloud_app",
        [
            pytest.param(None, id="cloud-unavailable"),
            pytest.param({}, id="cloud-empty"),
        ],
    )
    async def test_old_cache_gains_the_default_occupied_entry(
        self, app_storage, mock_supabase, temp_storage_dir, cloud_app
    ):
        """Cloud unreachable or empty: the cached app now turns off in occupied."""
        self._write_cache(temp_storage_dir, self._app_before_46())
        mock_supabase.fetch_app_with_actions = AsyncMock(return_value=cloud_app)
        if cloud_app is None:
            mock_supabase.fetch_activity_types = AsyncMock(return_value=None)

        await app_storage.async_initialize(mock_supabase, "test-instance", ["kitchen"])

        actions = app_storage.get_app("automatic_lighting")["activity_actions"]
        assert (
            actions["occupied"] == DEFAULT_AUTOLIGHT_APP["activity_actions"]["occupied"]
        )
        assert actions["movement"] == (
            DEFAULT_AUTOLIGHT_APP["activity_actions"]["movement"]
        )

    async def test_cache_of_release_0_5_0_gains_occupied(
        self, app_storage, temp_storage_dir
    ):
        """The default shipped in 0.5.0 (other descriptions) is migrated too."""
        self._write_cache(temp_storage_dir, AUTOLIGHT_APP_0_5_0)

        await app_storage.async_load()

        app = app_storage.get_app("automatic_lighting")
        assert (
            app["activity_actions"]["occupied"]
            == DEFAULT_AUTOLIGHT_APP["activity_actions"]["occupied"]
        )
        del app["activity_actions"]["occupied"]
        assert app == AUTOLIGHT_APP_0_5_0

    async def test_existing_occupied_entry_is_kept(self, app_storage, temp_storage_dir):
        """An occupied entry already cached (the cloud's, or a custom one) stays."""
        app = self._app_before_46()
        custom = {"activity_id": "occupied", "conditions": [], "actions": []}
        app["activity_actions"]["occupied"] = custom
        self._write_cache(temp_storage_dir, app)

        await app_storage.async_load()

        assert (
            app_storage.get_app("automatic_lighting")["activity_actions"]["occupied"]
            == custom
        )

    @staticmethod
    def _cloud_app_without_occupied():
        """A cloud app, sparse on purpose: no occupied rule, its own movement."""
        app = TestCachedAutolightGetsOccupied._app_before_46()
        app["activity_actions"]["movement"]["actions"][0]["data"] = {
            "brightness_pct": 40
        }
        return app

    async def test_cloud_app_without_occupied_is_left_alone_at_load(
        self, app_storage, temp_storage_dir
    ):
        """A cached app that is not the former const.py default never changes."""
        app = self._cloud_app_without_occupied()
        self._write_cache(temp_storage_dir, app)

        await app_storage.async_load()

        assert app_storage.get_app("automatic_lighting") == app

    @staticmethod
    def _with_created_at(app):
        app["created_at"] = "2025-10-26T12:00:00Z"
        return app

    @staticmethod
    def _with_on_exit_none(app):
        app["activity_actions"]["empty"]["on_exit"] = None
        return app

    @staticmethod
    def _cloud_shaped(app):
        """As fetch_app_with_actions returns it: created_at, on_exit everywhere."""
        app["created_at"] = "2025-10-26T12:00:00Z"
        app["activity_actions"]["empty"]["on_exit"] = None
        for action in app["activity_actions"].values():
            action["description"] = "Cloud description"
        return app

    @pytest.mark.parametrize(
        "shape",
        [
            pytest.param("_with_created_at", id="created-at"),
            pytest.param("_with_on_exit_none", id="empty-on-exit-none"),
            pytest.param("_cloud_shaped", id="cloud-shaped"),
        ],
    )
    async def test_cloud_marks_keep_the_cached_app_unchanged(
        self, app_storage, temp_storage_dir, shape
    ):
        """Same rules as the former default, but a cloud key: never migrated."""
        app = getattr(self, shape)(self._app_before_46())
        self._write_cache(temp_storage_dir, app)

        await app_storage.async_load()

        assert app_storage.get_app("automatic_lighting") == app

    async def test_cloud_app_without_occupied_is_left_alone_after_failed_sync(
        self, app_storage, mock_supabase, temp_storage_dir
    ):
        """Cloud error after the load: the cached cloud app stays strictly as is."""
        app = self._cloud_app_without_occupied()
        self._write_cache(temp_storage_dir, app)
        mock_supabase.fetch_activity_types = AsyncMock(
            side_effect=RuntimeError("cloud down")
        )
        mock_supabase.fetch_app_with_actions = AsyncMock(
            side_effect=RuntimeError("cloud down")
        )

        await app_storage.async_initialize(mock_supabase, "test-instance", ["kitchen"])

        assert app_storage.get_app("automatic_lighting") == app

    async def test_added_entry_is_a_copy(self, app_storage, temp_storage_dir):
        """Changing the cached entry never changes DEFAULT_AUTOLIGHT_APP."""
        self._write_cache(temp_storage_dir, self._app_before_46())

        await app_storage.async_load()
        app_storage.get_app("automatic_lighting")["activity_actions"]["occupied"][
            "logic"
        ] = "or"

        assert DEFAULT_AUTOLIGHT_APP["activity_actions"]["occupied"]["logic"] == "and"
