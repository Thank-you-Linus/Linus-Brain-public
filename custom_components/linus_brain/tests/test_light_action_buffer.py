"""
Unit tests for LightActionBuffer.

Tests the local buffering of unacknowledged light actions:
- Enqueue persistence and FIFO bound
- Load (empty, persisted, corrupted store)
- Replay semantics (ack-only removal, attempts cap, no blocking, re-entrancy)
- Synchronous, side-effect free pending counter
- Purge when the home refuses manual_actions (TK-996)
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from ..const import (
    LIGHT_ACTION_BUFFER_MAX_ATTEMPTS,
    LIGHT_ACTION_BUFFER_MAX_ENTRIES,
)
from ..utils import light_action_buffer as light_action_buffer_module
from ..utils.light_action_buffer import STORAGE_VERSION, LightActionBuffer


@pytest.fixture
def mock_store():
    """Mock the Home Assistant Store helper used by LightActionBuffer."""
    store = MagicMock()
    store.async_load = AsyncMock(return_value=None)
    store.async_save = AsyncMock(return_value=None)
    return store


@pytest.fixture
def buffer(mock_store):
    """Create a LightActionBuffer backed by a mocked Store."""
    with patch.object(light_action_buffer_module, "Store", return_value=mock_store):
        return LightActionBuffer(MagicMock())


def _payload(n: int) -> dict:
    return {"context_id": f"ctx-{n}", "entity_id": "light.kitchen", "n": n}


class TestLoad:
    """Tests for async_load()."""

    async def test_load_empty_store(self, buffer):
        """Nothing persisted yields an empty queue."""
        await buffer.async_load()
        assert buffer.get_pending_count() == 0

    async def test_load_persisted_entries(self, buffer, mock_store):
        """Persisted entries are restored."""
        mock_store.async_load.return_value = {
            "version": STORAGE_VERSION,
            "entries": [
                {"id": "a", "payload": _payload(1), "attempts": 2, "queued_at": "x"}
            ],
        }
        await buffer.async_load()
        assert buffer.get_pending_count() == 1

    async def test_load_corrupted_store_gives_empty_queue(self, buffer, mock_store):
        """A store that raises never propagates and yields an empty queue."""
        mock_store.async_load.side_effect = ValueError("corrupted")
        await buffer.async_load()
        assert buffer.get_pending_count() == 0

    async def test_load_is_idempotent(self, buffer, mock_store):
        """A second load does not hit the store again."""
        await buffer.async_load()
        await buffer.async_load()
        assert mock_store.async_load.await_count == 1


class TestEnqueue:
    """Tests for async_enqueue()."""

    async def test_enqueue_persists_entry(self, buffer, mock_store):
        """An enqueued payload is persisted with id, attempts and queued_at."""
        assert await buffer.async_enqueue(_payload(1)) is True

        saved = mock_store.async_save.call_args[0][0]
        assert saved["version"] == STORAGE_VERSION
        assert len(saved["entries"]) == 1
        entry = saved["entries"][0]
        assert entry["id"] == "ctx-1"
        assert entry["payload"] == _payload(1)
        assert entry["attempts"] == 0
        assert entry["queued_at"]

    async def test_enqueue_without_context_id_generates_id(self, buffer, mock_store):
        """A payload without context_id still gets a unique entry id."""
        await buffer.async_enqueue({"entity_id": "light.a"})
        entry = mock_store.async_save.call_args[0][0]["entries"][0]
        assert entry["id"]

    async def test_queue_is_bounded_fifo(self, buffer, mock_store):
        """The 101st entry evicts the oldest; size stays constant."""
        for n in range(LIGHT_ACTION_BUFFER_MAX_ENTRIES + 1):
            await buffer.async_enqueue(_payload(n))

        assert buffer.get_pending_count() == LIGHT_ACTION_BUFFER_MAX_ENTRIES
        saved = mock_store.async_save.call_args[0][0]["entries"]
        assert len(saved) == LIGHT_ACTION_BUFFER_MAX_ENTRIES
        assert saved[0]["payload"]["n"] == 1
        assert saved[-1]["payload"]["n"] == LIGHT_ACTION_BUFFER_MAX_ENTRIES

    async def test_enqueue_never_raises_on_save_failure(self, buffer, mock_store):
        """A failing store does not propagate."""
        mock_store.async_save.side_effect = OSError("disk full")
        assert await buffer.async_enqueue(_payload(1)) is False


class TestPendingCount:
    """Tests for get_pending_count()."""

    def test_is_synchronous(self, buffer):
        """The accessor is a plain function, not a coroutine function."""
        assert not asyncio.iscoroutinefunction(buffer.get_pending_count)
        assert buffer.get_pending_count() == 0

    async def test_counts_without_side_effects(self, buffer, mock_store):
        """Count reflects the queue and never touches the persisted content."""
        for n in range(3):
            await buffer.async_enqueue(_payload(n))
        saves = mock_store.async_save.call_count

        assert buffer.get_pending_count() == 3
        assert buffer.get_pending_count() == 3
        assert mock_store.async_save.call_count == saves
        assert isinstance(buffer.get_pending_count(), int)

    async def test_zero_after_full_replay(self, buffer):
        """All entries acknowledged leaves nothing pending."""
        for n in range(3):
            await buffer.async_enqueue(_payload(n))

        replayed = await buffer.async_replay_pending(AsyncMock(return_value=True))

        assert replayed == 3
        assert buffer.get_pending_count() == 0


class TestReplay:
    """Tests for async_replay_pending()."""

    async def test_refused_entry_is_kept_and_attempts_incremented(
        self, buffer, mock_store
    ):
        """An entry is removed only on ack: False keeps it, attempts + 1."""
        await buffer.async_enqueue(_payload(1))

        replayed = await buffer.async_replay_pending(AsyncMock(return_value=False))

        assert replayed == 0
        assert buffer.get_pending_count() == 1
        saved = mock_store.async_save.call_args[0][0]["entries"]
        assert saved[0]["attempts"] == 1

    async def test_raising_send_is_treated_as_refusal(self, buffer):
        """An exception from send keeps the entry and does not propagate."""
        await buffer.async_enqueue(_payload(1))

        replayed = await buffer.async_replay_pending(
            AsyncMock(side_effect=RuntimeError("boom"))
        )

        assert replayed == 0
        assert buffer.get_pending_count() == 1

    async def test_refused_entry_does_not_block_following(self, buffer):
        """Later entries are sent in the same replay despite a refused one."""
        for n in range(3):
            await buffer.async_enqueue(_payload(n))

        async def send(payload):
            return payload["n"] != 0

        replayed = await buffer.async_replay_pending(send)

        assert replayed == 2
        assert buffer.get_pending_count() == 1

    async def test_entry_discarded_at_attempt_cap(self, buffer, caplog):
        """A systematically refused entry is dropped at the cap with a warning."""
        await buffer.async_enqueue(_payload(1))
        send = AsyncMock(return_value=False)

        for _ in range(LIGHT_ACTION_BUFFER_MAX_ATTEMPTS - 1):
            await buffer.async_replay_pending(send)
        assert buffer.get_pending_count() == 1

        with caplog.at_level("WARNING"):
            await buffer.async_replay_pending(send)

        assert buffer.get_pending_count() == 0
        assert "Discarding light action" in caplog.text

    async def test_concurrent_replays_send_each_entry_once(self, buffer):
        """Two concurrent replays over N entries call send exactly N times."""
        n_entries = 5
        for n in range(n_entries):
            await buffer.async_enqueue(_payload(n))

        async def send(payload):
            await asyncio.sleep(0)
            return True

        mock_send = AsyncMock(side_effect=send)

        results = await asyncio.gather(
            buffer.async_replay_pending(mock_send),
            buffer.async_replay_pending(mock_send),
        )

        assert mock_send.await_count == n_entries
        assert sorted(results) == [0, n_entries]
        assert buffer.get_pending_count() == 0

    async def test_replay_flag_reset_after_exception_in_save(self, buffer, mock_store):
        """The re-entrancy flag is released even if the replay fails midway."""
        await buffer.async_enqueue(_payload(1))
        mock_store.async_save.side_effect = OSError("disk full")

        await buffer.async_replay_pending(AsyncMock(return_value=True))

        mock_store.async_save.side_effect = None
        await buffer.async_enqueue(_payload(2))
        assert await buffer.async_replay_pending(AsyncMock(return_value=True)) == 1


class TestPurge:
    """Tests for async_purge() (manual_actions refused, TK-996)."""

    async def test_purge_drops_every_entry_and_persists(
        self, buffer, mock_store, caplog
    ):
        """Every pending entry is dropped, the empty queue saved, the count logged."""
        for n in range(3):
            await buffer.async_enqueue(_payload(n))
        mock_store.async_save.reset_mock()
        caplog.set_level("INFO", logger=light_action_buffer_module.__name__)

        assert await buffer.async_purge() == 3

        assert buffer.get_pending_count() == 0
        saved = mock_store.async_save.call_args[0][0]
        assert saved["entries"] == []
        infos = [r for r in caplog.records if r.levelname == "INFO"]
        assert [r.getMessage() for r in infos] == [
            "Dropped 3 pending light actions: manual adjustments are no longer "
            "accepted"
        ]

    async def test_purge_of_an_empty_buffer_writes_nothing(self, buffer, mock_store):
        """Nothing pending: nothing dropped, nothing saved."""
        assert await buffer.async_purge() == 0
        mock_store.async_save.assert_not_awaited()

    async def test_purge_loads_the_store_first(self, buffer, mock_store):
        """Entries persisted by an earlier run are dropped too."""
        mock_store.async_load.return_value = {
            "version": STORAGE_VERSION,
            "entries": [
                {"id": "a", "payload": _payload(1), "attempts": 0, "queued_at": "x"}
            ],
        }

        assert await buffer.async_purge() == 1
        assert buffer.get_pending_count() == 0

    async def test_purge_never_raises(self, buffer, mock_store):
        """A failing store never propagates out of the purge; memory is emptied."""
        await buffer.async_enqueue(_payload(1))
        mock_store.async_save.side_effect = OSError("disk full")

        await buffer.async_purge()
        assert buffer.get_pending_count() == 0

    async def test_unsaved_purge_is_not_reported_as_done(self, buffer, mock_store):
        """The store not written: nothing durably dropped, said as an error."""
        await buffer.async_enqueue(_payload(1))
        mock_store.async_save.side_effect = OSError("disk full")

        with patch.object(light_action_buffer_module, "_LOGGER") as logger:
            assert await buffer.async_purge() == 0

        logger.error.assert_called()
        logger.info.assert_not_called()


class TestDropQueuedBefore:
    """async_drop_queued_before drops what was queued before a withdrawal."""

    CUTOFF = dt_util.parse_datetime("2026-12-24T12:00:00+00:00")

    @staticmethod
    def _stored(*queued_at: object) -> dict:
        return {
            "version": STORAGE_VERSION,
            "entries": [
                {"id": f"ctx-{n}", "payload": _payload(n), "queued_at": value}
                for n, value in enumerate(queued_at)
            ],
        }

    async def test_drops_entries_at_or_before_the_cutoff(self, buffer, mock_store):
        mock_store.async_load.return_value = self._stored(
            "2026-12-24T11:59:59+00:00",
            "2026-12-24T12:00:00+00:00",
            "2026-12-24T12:00:01+00:00",
        )

        assert await buffer.async_drop_queued_before(self.CUTOFF) == 2

        assert buffer.get_pending_count() == 1
        saved = mock_store.async_save.await_args.args[0]
        assert [e["id"] for e in saved["entries"]] == ["ctx-2"]

    async def test_unreadable_queue_time_is_dropped(self, buffer, mock_store):
        mock_store.async_load.return_value = self._stored(
            None, "not a date", "2026-12-24T13:00:00"
        )

        assert await buffer.async_drop_queued_before(self.CUTOFF) == 3
        assert buffer.get_pending_count() == 0

    async def test_no_cutoff_drops_nothing(self, buffer, mock_store):
        mock_store.async_load.return_value = self._stored("2026-12-01T00:00:00+00:00")

        assert await buffer.async_drop_queued_before(None) == 0
        mock_store.async_load.assert_not_awaited()
        mock_store.async_save.assert_not_awaited()

    async def test_nothing_to_drop_writes_nothing(self, buffer, mock_store):
        mock_store.async_load.return_value = self._stored("2026-12-25T00:00:00+00:00")

        assert await buffer.async_drop_queued_before(self.CUTOFF) == 0
        assert buffer.get_pending_count() == 1
        mock_store.async_save.assert_not_awaited()

    async def test_never_raises(self, buffer, mock_store):
        mock_store.async_load.return_value = self._stored("2026-12-01T00:00:00+00:00")
        mock_store.async_save.side_effect = OSError("disk full")

        assert await buffer.async_drop_queued_before(self.CUTOFF) == 1
        assert buffer.get_pending_count() == 0


class TestEnqueueAccepted:
    """async_enqueue(accepted=...) reads the consent under its lock (TK-996)."""

    async def test_refused_payload_is_not_buffered(self, buffer, mock_store):
        assert await buffer.async_enqueue(_payload(1), accepted=lambda: False) is False
        assert buffer.get_pending_count() == 0
        mock_store.async_save.assert_not_awaited()

    async def test_accepted_payload_is_buffered(self, buffer):
        assert await buffer.async_enqueue(_payload(1), accepted=lambda: True) is True
        assert buffer.get_pending_count() == 1

    async def test_consent_is_read_after_a_purge_holding_the_lock(self, buffer):
        """A purge in progress is waited for, then the refusal is read."""
        consent = {"manual_actions": True}
        async with buffer._lock:
            enqueue = asyncio.create_task(
                buffer.async_enqueue(
                    _payload(1), accepted=lambda: consent["manual_actions"]
                )
            )
            await asyncio.sleep(0)
            consent["manual_actions"] = False
        assert await enqueue is False
        assert buffer.get_pending_count() == 0
