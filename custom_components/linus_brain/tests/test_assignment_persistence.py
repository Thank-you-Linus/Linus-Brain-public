"""
Tests that area assignments survive a reload of the entry (TK-930).

Assignments (area -> app) live only in the local app cache,
`.storage/linus_brain.apps`. They are written in Home Assistant (default
creation, reset of an area's preferences, deletion) and must be read back at
the next load, whatever the cloud answers: with data, empty, unreachable
(timeout, HTTP 503) or failing inside one of its fetches. Default assignments
are created only while they never were (no file, or a file whose defaults
were never created), and again on an unreadable file, with a storage error
distinct from the first-installation message.

Every scenario runs the real setup and reload of the entry, with the real
SupabaseClient on a fake HTTP session (FakeCloud).
"""

import copy
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from pytest_homeassistant_custom_component.common import MockConfigEntry

from ..const import (
    CONF_CONTRACT_ACCEPTED,
    CONFIG_ENTRY_VERSION,
    DEFAULT_ACTIVITY_TYPES,
    DEFAULT_AUTOLIGHT_APP,
    DOMAIN,
)
from ..utils.app_storage import STORAGE_KEY
from .test_degraded_mode import FakeCloud, _FakeResponse, _integration_module

HA_UUID = "ha-installation-uuid-assignments"
APP_VERSION = "2026-01-01T00:00:00+00:00"
SEEDED_AT = "2025-06-01T10:00:00+00:00"

FIRST_INSTALL_LOG = "No assignment storage found (first installation)"
UNREADABLE_LOG = "Assignment storage unreadable"
DEFAULTS_LOGS = ("creating default assignments", "default automatic_lighting")


class AssignmentCloud(FakeCloud):
    """
    FakeCloud that serves the activities and the automatic_lighting app.

    `content` is "data" (activity_types, rpc/get_latest_app_version,
    automation_apps and app_activity_actions answer with rows) or "empty" (the
    FakeCloud defaults: no activity, no published app version).
    """

    def __init__(self) -> None:
        super().__init__()
        self.content = "data"

    def _route(self, verb: str, path: str, body: Any) -> _FakeResponse:
        if self.content == "data":
            if path == "activity_types":
                return _FakeResponse(
                    200, [copy.deepcopy(a) for a in DEFAULT_ACTIVITY_TYPES.values()]
                )
            if path == "rpc/get_latest_app_version":
                return _FakeResponse(200, APP_VERSION)
            if path == "automation_apps":
                app = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
                del app["activity_actions"]
                app["created_at"] = APP_VERSION
                return _FakeResponse(200, [app])
            if path == "app_activity_actions":
                actions = DEFAULT_AUTOLIGHT_APP["activity_actions"]
                return _FakeResponse(200, [copy.deepcopy(a) for a in actions.values()])
        return super()._route(verb, path, body)


def _assignment(area_id: str, overrides: dict[str, Any] | None = None) -> dict:
    """A user-made assignment, distinguishable from a default one."""
    return {
        "area_id": area_id,
        "app_id": "automatic_lighting",
        "enabled": True,
        "created_at": SEEDED_AT,
        "is_default": False,
        "config_overrides": overrides or {"inactive_timeout": 42},
    }


@pytest.fixture
def persist_hass(
    hass: HomeAssistant, expose_repo_integration: None, tmp_path: Path
) -> HomeAssistant:
    """A Home Assistant with a private config dir and no area."""
    hass.config.config_dir = str(tmp_path)
    hass.data["core.uuid"] = HA_UUID
    return hass


@pytest.fixture
def cloud() -> Any:
    """The assignment cloud, served for the whole test (setup and reloads)."""
    fake = AssignmentCloud()
    with patch.object(
        _integration_module("utils.supabase_client"),
        "async_get_clientsession",
        return_value=fake,
    ):
        yield fake


def _add_areas(hass: HomeAssistant, *names: str) -> None:
    registry = ar.async_get(hass)
    for name in names:
        registry.async_create(name)


def _storage_file(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(".storage")) / STORAGE_KEY


def _seed(hass: HomeAssistant, content: dict[str, Any] | str) -> None:
    """Write the app cache before setup, as a previous run would have left it."""
    path = _storage_file(hass)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text)


def _cache(assignments: Any, initialized: bool | None = None) -> dict[str, Any]:
    """A cache file as a previous cloud sync wrote it, with these assignments."""
    data: dict[str, Any] = {
        "version": 1,
        "activities": copy.deepcopy(DEFAULT_ACTIVITY_TYPES),
        "apps": {"automatic_lighting": copy.deepcopy(DEFAULT_AUTOLIGHT_APP)},
        "assignments": assignments,
        "synced_at": None,
        "is_fallback": True,
    }
    if initialized is not None:
        data["assignments_initialized"] = initialized
    return data


def _on_disk(hass: HomeAssistant) -> dict[str, Any]:
    return json.loads(_storage_file(hass).read_text())


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        unique_id=HA_UUID,
        data={CONF_CONTRACT_ACCEPTED: True},
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def _engine_assignments(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    return hass.data[DOMAIN][entry.entry_id]["rule_engine"]._assignments


def _logged(caplog: pytest.LogCaptureFixture, text: str, level: int | None = None):
    return [
        r
        for r in caplog.records
        if text in r.getMessage() and (level is None or r.levelno == level)
    ]


def _announced_defaults(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if any(text in r.getMessage() for text in DEFAULTS_LOGS)
    ]


class TestWritesSurviveReload:
    """Each assignment write is read back after a reload (criterion 2)."""

    @pytest.mark.parametrize("content", ["data", "empty"])
    async def test_reset_preferences_survives_reload(
        self, persist_hass, cloud, content
    ):
        """The reset overrides and the original created_at come back."""
        cloud.content = content
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(
            persist_hass,
            _cache(
                {"kitchen": _assignment("kitchen"), "bedroom": _assignment("bedroom")}
            ),
        )
        entry = await _setup(persist_hass)

        await persist_hass.services.async_call(
            DOMAIN, "reset_app_preferences", {"area_id": "kitchen"}, blocking=True
        )
        await _reload(persist_hass, entry)

        for kitchen in (
            _engine_assignments(persist_hass, entry)["kitchen"],
            _on_disk(persist_hass)["assignments"]["kitchen"],
        ):
            assert kitchen["config_overrides"] == {}
            assert kitchen["created_at"] == SEEDED_AT

    @pytest.mark.parametrize("content", ["data", "empty"])
    async def test_reset_write_survives_reload(self, persist_hass, cloud, content):
        """The write the reset service makes (services.py:547-551) is read back."""
        cloud.content = content
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(
            persist_hass,
            _cache(
                {"kitchen": _assignment("kitchen"), "bedroom": _assignment("bedroom")}
            ),
        )
        entry = await _setup(persist_hass)

        app_storage = persist_hass.data[DOMAIN][entry.entry_id][
            "coordinator"
        ].app_storage
        assignment = app_storage.get_assignment("kitchen")
        assignment["config_overrides"] = {}
        app_storage.set_assignment("kitchen", assignment)
        assert await app_storage.async_save()
        await _reload(persist_hass, entry)

        for kitchen in (
            _engine_assignments(persist_hass, entry)["kitchen"],
            _on_disk(persist_hass)["assignments"]["kitchen"],
        ):
            assert kitchen["config_overrides"] == {}
            assert kitchen["created_at"] == SEEDED_AT

    @pytest.mark.parametrize("content", ["data", "empty"])
    async def test_delete_survives_reload(self, persist_hass, cloud, content):
        """A deleted assignment stays deleted, the other one stays."""
        cloud.content = content
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(
            persist_hass,
            _cache(
                {"kitchen": _assignment("kitchen"), "bedroom": _assignment("bedroom")}
            ),
        )
        entry = await _setup(persist_hass)

        rule_engine = persist_hass.data[DOMAIN][entry.entry_id]["rule_engine"]
        assert await rule_engine.delete_assignment("kitchen")
        await _reload(persist_hass, entry)

        for assignments in (
            _engine_assignments(persist_hass, entry),
            _on_disk(persist_hass)["assignments"],
        ):
            assert "kitchen" not in assignments
            assert assignments["bedroom"] == _assignment("bedroom")


class TestReloadKeepsAssignments:
    """Whatever the cloud answers, a reload keeps the assignments (criterion 3)."""

    @staticmethod
    async def _assert_kept(hass, caplog) -> None:
        seeded = {
            "kitchen": _assignment("kitchen"),
            "bedroom": _assignment("bedroom", {"inactive_timeout": 7}),
        }
        _add_areas(hass, "Kitchen", "Bedroom")
        _seed(hass, _cache(copy.deepcopy(seeded)))

        entry = await _setup(hass)
        await _reload(hass, entry)

        assert _engine_assignments(hass, entry) == seeded
        assert _on_disk(hass)["assignments"] == seeded
        assert _announced_defaults(caplog) == []

    @pytest.mark.parametrize("mode", ["data", "empty", "http_503", "timeout"])
    async def test_reload_keeps_assignments(self, persist_hass, cloud, caplog, mode):
        """Cloud with data, empty, or unreachable on both outage modes."""
        caplog.set_level(logging.INFO)
        if mode in ("data", "empty"):
            cloud.content = mode
            served = "ok"
        else:
            cloud.mode = mode
            served = mode

        await self._assert_kept(persist_hass, caplog)

        assert cloud.count(served) >= 1

    @pytest.mark.parametrize(
        "failing", ["fetch_activity_types", "fetch_app_with_actions"]
    )
    async def test_reload_keeps_assignments_when_a_fetch_raises(
        self, persist_hass, cloud, caplog, failing
    ):
        """One cloud fetch raising inside the sync (cloud_failed branches)."""
        caplog.set_level(logging.INFO)
        client_class = _integration_module("utils.supabase_client").SupabaseClient

        with patch.object(
            client_class, failing, side_effect=RuntimeError("fetch exploded")
        ):
            await self._assert_kept(persist_hass, caplog)

        assert cloud.count("ok") >= 1
        assert _logged(caplog, "fetch exploded")


class TestLoadStates:
    """Default assignments depend on the state of the local storage (criterion 4)."""

    async def test_no_file_creates_and_saves_defaults(
        self, persist_hass, cloud, caplog
    ):
        """First installation: one default per area, on disk, with its message."""
        caplog.set_level(logging.INFO)
        _add_areas(persist_hass, "Kitchen", "Bedroom")

        await _setup(persist_hass)

        on_disk = _on_disk(persist_hass)
        assert set(on_disk["assignments"]) == {"kitchen", "bedroom"}
        assert all(a["is_default"] for a in on_disk["assignments"].values())
        assert on_disk["assignments_initialized"] is True
        assert _logged(caplog, FIRST_INSTALL_LOG, logging.INFO)
        assert not _logged(caplog, UNREADABLE_LOG)

    async def test_file_without_assignment_recreates_nothing(
        self, persist_hass, cloud, caplog
    ):
        """All assignments deleted: none is recreated, at setup or reload."""
        caplog.set_level(logging.INFO)
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(persist_hass, _cache({}, initialized=True))

        entry = await _setup(persist_hass)
        await _reload(persist_hass, entry)

        assert _engine_assignments(persist_hass, entry) == {}
        assert _on_disk(persist_hass)["assignments"] == {}
        assert _announced_defaults(caplog) == []

    async def test_corrupt_file_recreates_defaults_with_storage_error(
        self, persist_hass, cloud, caplog
    ):
        """Unreadable file: defaults again, logged as a storage error."""
        caplog.set_level(logging.INFO)
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(persist_hass, "{not json")

        entry = await _setup(persist_hass)

        assert set(_engine_assignments(persist_hass, entry)) == {"kitchen", "bedroom"}
        assert set(_on_disk(persist_hass)["assignments"]) == {"kitchen", "bedroom"}
        assert _logged(caplog, UNREADABLE_LOG, logging.ERROR)
        assert not _logged(caplog, FIRST_INSTALL_LOG)

    async def test_assignments_not_a_dict_is_unreadable(
        self, persist_hass, cloud, caplog
    ):
        """A non-dict assignments value: defaults recreated and saved as a dict."""
        caplog.set_level(logging.INFO)
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(persist_hass, _cache(["kitchen"], initialized=True))

        entry = await _setup(persist_hass)

        assert set(_engine_assignments(persist_hass, entry)) == {"kitchen", "bedroom"}
        on_disk = _on_disk(persist_hass)["assignments"]
        assert isinstance(on_disk, dict)
        assert set(on_disk) == {"kitchen", "bedroom"}
        assert _logged(caplog, UNREADABLE_LOG, logging.ERROR)

    async def test_first_install_without_area_then_area_added(
        self, persist_hass, cloud
    ):
        """No area at first setup: the area added later gets its default."""
        entry = await _setup(persist_hass)
        assert _on_disk(persist_hass)["assignments"] == {}
        assert not _on_disk(persist_hass).get("assignments_initialized")

        _add_areas(persist_hass, "Kitchen")
        await _reload(persist_hass, entry)

        assert set(_on_disk(persist_hass)["assignments"]) == {"kitchen"}
        assert _on_disk(persist_hass)["assignments_initialized"] is True

    async def test_failed_default_creation_is_retried_at_reload(
        self, persist_hass, cloud
    ):
        """The save of the defaults fails: they are created at the next load."""
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        storage_class = _integration_module("utils.app_storage").AppStorage
        original_save = storage_class.async_save

        async def failing_save(self: Any) -> bool:
            # The first save that carries assignments is the final save of
            # _ensure_default_assignments
            if self._data.get("assignments"):
                raise RuntimeError("disk full")
            return await original_save(self)

        with patch.object(storage_class, "async_save", failing_save):
            entry = await _setup(persist_hass)
        assert _on_disk(persist_hass)["assignments"] == {}

        await _reload(persist_hass, entry)

        on_disk = _on_disk(persist_hass)
        assert set(on_disk["assignments"]) == {"kitchen", "bedroom"}
        assert on_disk["assignments_initialized"] is True

    async def test_existing_assignments_without_marker_are_migrated(
        self, persist_hass, cloud, caplog
    ):
        """A cache written before the marker: marker set, nothing created."""
        caplog.set_level(logging.INFO)
        _add_areas(persist_hass, "Kitchen", "Bedroom")
        _seed(persist_hass, _cache({"kitchen": _assignment("kitchen")}))

        entry = await _setup(persist_hass)

        assert _engine_assignments(persist_hass, entry) == {
            "kitchen": _assignment("kitchen")
        }
        on_disk = _on_disk(persist_hass)
        assert on_disk["assignments_initialized"] is True
        assert on_disk["assignments"] == {"kitchen": _assignment("kitchen")}
        assert _announced_defaults(caplog) == []
