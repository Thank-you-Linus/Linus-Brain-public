"""
Unit tests for InstanceStore.

Tests the persistent storage of the cloud instance identity:
- Empty load when nothing is persisted
- Save then load round-trip
- Refusal to persist a falsy instance_id
- Corruption recovery (load/save never raise)
- The anonymous session and the recovery secret (TK-194): kept without an
  instance_id, merged into one write, a version 1 file still read
- The local day of the last sign of life (TK-995): kept by every other write
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ..utils import instance_store as instance_store_module
from ..utils.instance_store import STORAGE_KEY, STORAGE_VERSION, InstanceStore


@pytest.fixture
def mock_store():
    """Mock the Home Assistant Store helper used by InstanceStore."""
    store = MagicMock()
    store.async_load = AsyncMock(return_value=None)
    store.async_save = AsyncMock(return_value=None)
    return store


@pytest.fixture
def instance_store(mock_store):
    """Create an InstanceStore backed by a mocked Store."""
    with patch.object(instance_store_module, "Store", return_value=mock_store):
        return InstanceStore(MagicMock())


class TestInstanceStoreLoad:
    """Tests for InstanceStore.async_load()."""

    async def test_load_returns_empty_when_nothing_persisted(
        self, instance_store, mock_store
    ):
        """An empty store yields an empty identity, not an exception."""
        mock_store.async_load.return_value = None

        identity = await instance_store.async_load()

        assert identity == {}

    async def test_load_returns_persisted_identity(self, instance_store, mock_store):
        """A persisted payload is returned with both identity fields."""
        mock_store.async_load.return_value = {
            "version": STORAGE_VERSION,
            "instance_id": "instance-abc",
            "ha_installation_id": "ha-uuid-1",
        }

        identity = await instance_store.async_load()

        assert identity["instance_id"] == "instance-abc"
        assert identity["ha_installation_id"] == "ha-uuid-1"

    async def test_load_keeps_the_session_without_instance_id(
        self, instance_store, mock_store
    ):
        """A session saved before the first register is kept, without identity."""
        mock_store.async_load.return_value = {
            "version": STORAGE_VERSION,
            "access_token": "a",
            "refresh_token": "r",
            "expires_at": 1.0,
            "user_id": "u",
        }

        identity = await instance_store.async_load()

        assert "instance_id" not in identity
        assert identity["refresh_token"] == "r"

    async def test_load_recovers_from_corrupted_store(self, instance_store, mock_store):
        """A corrupted store returns {} instead of raising."""
        mock_store.async_load.side_effect = ValueError("corrupted JSON")

        identity = await instance_store.async_load()

        assert identity == {}


class TestInstanceStoreSave:
    """Tests for InstanceStore.async_save()."""

    async def test_save_then_load_round_trip(self, instance_store, mock_store):
        """Saving writes the expected payload, which loads back identically."""
        saved = await instance_store.async_save("instance-abc", "ha-uuid-1")

        assert saved is True
        payload = mock_store.async_save.call_args[0][0]
        assert payload["instance_id"] == "instance-abc"
        assert payload["ha_installation_id"] == "ha-uuid-1"
        assert payload["version"] == STORAGE_VERSION

        mock_store.async_load.return_value = payload
        identity = await instance_store.async_load()

        assert identity["instance_id"] == "instance-abc"
        assert identity["ha_installation_id"] == "ha-uuid-1"

    async def test_save_refuses_empty_instance_id(self, instance_store, mock_store):
        """A falsy instance_id is never persisted."""
        saved = await instance_store.async_save("", "ha-uuid-1")

        assert saved is False
        mock_store.async_save.assert_not_called()

    async def test_save_returns_false_on_storage_error(
        self, instance_store, mock_store
    ):
        """A storage failure returns False instead of raising."""
        mock_store.async_save.side_effect = OSError("disk full")

        saved = await instance_store.async_save("instance-abc", "ha-uuid-1")

        assert saved is False


class TestSessionAndSecret:
    """The anonymous session and the recovery secret (TK-194)."""

    SESSION = {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": 1_900_000_000.0,
        "user_id": "user-1",
    }

    async def test_round_trip_with_session_and_secret(self, instance_store, mock_store):
        """Identity, secret and session come back as written."""
        assert await instance_store.async_save_session(self.SESSION)
        assert await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")

        payload = mock_store.async_save.call_args[0][0]
        assert payload == {
            "version": STORAGE_VERSION,
            "instance_id": "instance-abc",
            "ha_installation_id": "ha-uuid-1",
            "recovery_secret": "s-1",
            **self.SESSION,
        }
        mock_store.async_load.return_value = payload
        assert await instance_store.async_load() == {
            k: v for k, v in payload.items() if k != "version"
        }

    async def test_identity_and_secret_go_in_one_write(
        self, instance_store, mock_store
    ):
        """The secret is never written apart from its instance_id."""
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")

        assert mock_store.async_save.call_count == 1

    async def test_saving_without_secret_keeps_the_stored_one(
        self, instance_store, mock_store
    ):
        """async_save without a secret never erases the known one."""
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        await instance_store.async_save("instance-abc", "ha-uuid-1")

        assert mock_store.async_save.call_args[0][0]["recovery_secret"] == "s-1"

    async def test_version_1_file_is_a_session_less_identity(
        self, instance_store, mock_store
    ):
        """A file written before TK-194 (identity only) is still valid."""
        mock_store.async_load.return_value = {
            "version": 1,
            "instance_id": "instance-abc",
            "ha_installation_id": "ha-uuid-1",
        }

        assert await instance_store.async_load() == {
            "instance_id": "instance-abc",
            "ha_installation_id": "ha-uuid-1",
        }

    async def test_forget_instance_keeps_session_and_secret(
        self, instance_store, mock_store
    ):
        """An orphan instance_id is dropped, the session and secret stay."""
        await instance_store.async_save_session(self.SESSION)
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")

        assert await instance_store.async_forget_instance()

        payload = mock_store.async_save.call_args[0][0]
        assert "instance_id" not in payload
        assert payload["recovery_secret"] == "s-1"
        assert payload["refresh_token"] == "refresh-1"

    async def test_removing_the_session_keeps_the_identity(
        self, instance_store, mock_store
    ):
        """A lost session is removed without touching the identity."""
        await instance_store.async_save_session(self.SESSION)
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")

        assert await instance_store.async_save_session(None)

        payload = mock_store.async_save.call_args[0][0]
        assert not set(self.SESSION) & set(payload)
        assert payload["instance_id"] == "instance-abc"

    async def test_failed_write_leaves_memory_unchanged(
        self, instance_store, mock_store
    ):
        """A write failure keeps the previous record in memory."""
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        mock_store.async_save.side_effect = OSError("disk full")

        assert (
            await instance_store.async_save("instance-new", "ha-uuid-1", "s-2") is False
        )

        mock_store.async_save.side_effect = None
        await instance_store.async_save_session(self.SESSION)
        payload = mock_store.async_save.call_args[0][0]
        assert payload["instance_id"] == "instance-abc"
        assert payload["recovery_secret"] == "s-1"

    async def test_tokens_and_secret_are_never_logged(
        self, instance_store, mock_store, caplog
    ):
        """No log line carries a token or the recovery secret."""
        caplog.set_level(logging.DEBUG)
        await instance_store.async_save_session(self.SESSION)
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-secret")
        mock_store.async_load.return_value = mock_store.async_save.call_args[0][0]
        await instance_store.async_load()

        for value in ("access-1", "refresh-1", "s-secret"):
            assert value not in caplog.text


class TestLastSeenDay:
    """Tests for the day of the last sign of life."""

    @pytest.fixture(autouse=True)
    def readable_store(self, mock_store):
        """What was saved is what a load returns, as the real Store does."""

        async def _save(data):
            mock_store.async_load.return_value = data

        mock_store.async_save.side_effect = _save

    async def test_day_survives_a_reload(self, instance_store, mock_store):
        """The saved day is read back with the identity."""
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        assert await instance_store.async_save_last_seen_day("2026-12-24") is True

        stored = await instance_store.async_load()

        assert stored["last_seen_day"] == "2026-12-24"
        assert stored["instance_id"] == "instance-abc"
        assert stored["recovery_secret"] == "s-1"

    async def test_every_other_write_keeps_the_day(self, instance_store, mock_store):
        """Forgetting, registering again or losing the session keeps the day."""
        await instance_store.async_save_last_seen_day("2026-12-24")

        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        await instance_store.async_forget_instance()
        await instance_store.async_save("instance-new", "ha-uuid-1", "s-2")
        await instance_store.async_save_session(None)

        payload = mock_store.async_save.call_args[0][0]
        assert payload["last_seen_day"] == "2026-12-24"
        assert payload["instance_id"] == "instance-new"

    async def test_failed_write_does_not_keep_the_day(self, instance_store, mock_store):
        """A day that could not be written is not remembered as written."""
        mock_store.async_save.side_effect = OSError("disk full")
        assert await instance_store.async_save_last_seen_day("2026-12-24") is False

        mock_store.async_save.side_effect = None
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        assert "last_seen_day" not in mock_store.async_save.call_args[0][0]

    @pytest.mark.parametrize("read_back", ["old_record", "nothing", "error"])
    async def test_a_write_error_the_store_only_logs_is_seen(
        self, instance_store, mock_store, read_back
    ):
        """Home Assistant's Store does not raise a write error: read back."""
        await instance_store.async_save("instance-abc", "ha-uuid-1", "s-1")
        mock_store.async_save.side_effect = None
        if read_back == "nothing":
            mock_store.async_load.return_value = None
        elif read_back == "error":
            mock_store.async_load.side_effect = OSError("unreadable")

        assert await instance_store.async_save_last_seen_day("2026-12-24") is False

        await instance_store.async_save_session(None)
        payload = mock_store.async_save.call_args[0][0]
        assert "last_seen_day" not in payload
        assert payload["recovery_secret"] == "s-1"


class TestInstanceStoreConfiguration:
    """Tests for the storage key/version contract."""

    def test_storage_key_is_domain_scoped(self):
        """The storage key is namespaced under the integration domain."""
        assert STORAGE_KEY == "linus_brain.instance"
        assert STORAGE_VERSION == 1
