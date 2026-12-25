"""
Tests of the config entry migration v1 -> v2 (TK-194), then 2.1 -> 2.2
(TK-996: consent per data category).

An entry created with a typed Supabase URL and key is migrated in place, with
no network: the URL and the key are dropped, the unique_id becomes the Home
Assistant installation id, and everything else is kept (entry_id, consent and
its date, hence the end of the learning phase, options, entities, devices).
The migration succeeds whatever the cloud does (up, timing out, answering
503). Two v1 entries on the same installation: the second one is not
migrated, stays intact and is reported by one warning.
"""

import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from ..const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONTRACT_ACCEPTED,
    CONF_CONTRACT_ACCEPTED_AT,
    CONF_CONTRACT_VERSION,
    CONF_INACTIVE_TIMEOUT,
    CONF_SUPABASE_KEY,
    CONF_SUPABASE_URL,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    LEGACY_CREDENTIAL_KEYS,
    SUPABASE_URL,
)
from .test_degraded_mode import FakeCloud, _integration_module

HA_UUID = "ha-installation-uuid-migration"
ACCEPTED_AT = "2026-10-01T09:30:00+00:00"
LEGACY_DATA = {
    CONF_SUPABASE_URL: SUPABASE_URL,
    CONF_SUPABASE_KEY: "old-typed-key",
    CONF_CONTRACT_ACCEPTED: True,
    CONF_CONTRACT_VERSION: "1",
    CONF_CONTRACT_ACCEPTED_AT: ACCEPTED_AT,
}
OPTIONS = {CONF_INACTIVE_TIMEOUT: 90}
# A consent given before TK-996 covers every category of that time
BETA_ACCEPTED = {"manual_actions": True}
SWITCH_UNIQUE_ID = f"{DOMAIN}_feature_automatic_lighting_salon"


@pytest.fixture
def migration_hass(
    hass: HomeAssistant, expose_repo_integration: None, tmp_path: Any
) -> HomeAssistant:
    """A Home Assistant whose installation id is known, with a private config dir."""
    hass.config.config_dir = str(tmp_path)
    hass.data["core.uuid"] = HA_UUID
    return hass


@pytest.fixture
def fake_cloud() -> FakeCloud:
    return FakeCloud()


def _v1_entry(hass: HomeAssistant, data: dict[str, Any] | None = None, **kw):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=kw.pop("unique_id", None),
        data=dict(LEGACY_DATA if data is None else data),
        options=dict(OPTIONS),
        **kw,
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass: HomeAssistant, entry, fake_cloud: FakeCloud, mode: str):
    fake_cloud.mode = mode
    with patch.object(
        _integration_module("utils.supabase_client"),
        "async_get_clientsession",
        return_value=fake_cloud,
    ):
        result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


async def _unload_all(hass: HomeAssistant) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class TestMigration:
    """A v1 entry is migrated in place, network or not."""

    @pytest.mark.parametrize("mode", ["ok", "timeout", "http_503"])
    async def test_v1_entry_is_migrated_in_place(
        self, migration_hass, fake_cloud, mode
    ):
        hass = migration_hass
        entry = _v1_entry(hass)
        entry_id = entry.entry_id
        learning_end = _integration_module("utils.learning_phase").learning_phase_end
        end_before = learning_end(entry)

        entity = er.async_get(hass).async_get_or_create(
            "switch",
            DOMAIN,
            SWITCH_UNIQUE_ID,
            suggested_object_id=SWITCH_UNIQUE_ID,
            config_entry=entry,
        )
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "linus_brain_hub")}
        )

        assert await _setup(hass, entry, fake_cloud, mode) is True

        assert entry.state is ConfigEntryState.LOADED
        assert entry.version == CONFIG_ENTRY_VERSION == 2
        assert entry.entry_id == entry_id
        assert entry.unique_id == HA_UUID
        assert not set(LEGACY_CREDENTIAL_KEYS) & set(entry.data)
        assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION == 2
        assert entry.data == {
            CONF_CONTRACT_ACCEPTED: True,
            CONF_CONTRACT_VERSION: "1",
            CONF_CONTRACT_ACCEPTED_AT: ACCEPTED_AT,
            CONF_CONSENT_CATEGORIES: BETA_ACCEPTED,
        }
        assert learning_end(entry) == end_before
        assert entry.options == OPTIONS

        kept = er.async_get(hass).async_get(entity.entity_id)
        assert kept is not None
        assert kept.config_entry_id == entry_id
        kept_device = dr.async_get(hass).async_get(device.id)
        assert kept_device is not None
        assert entry_id in kept_device.config_entries

        await _unload_all(hass)

    async def test_url_and_api_key_variants_are_dropped(
        self, migration_hass, fake_cloud
    ):
        """The older `url` / `api_key` spellings go as well."""
        data = {CONF_URL: SUPABASE_URL + "/", CONF_API_KEY: "k"}
        entry = _v1_entry(migration_hass, {**data, CONF_CONTRACT_ACCEPTED: True})

        assert await _setup(migration_hass, entry, fake_cloud, "timeout") is True

        assert entry.data == {
            CONF_CONTRACT_ACCEPTED: True,
            CONF_CONSENT_CATEGORIES: BETA_ACCEPTED,
        }
        await _unload_all(migration_hass)

    @pytest.mark.parametrize(
        "typed",
        [
            {CONF_SUPABASE_URL: "https://old-project.supabase.co"},
            {CONF_URL: "https://my-own.supabase.co/"},
        ],
    )
    async def test_foreign_address_asks_the_consent_again(
        self, migration_hass, fake_cloud, typed
    ):
        """Consent given for a home's own address does not cover the Linus cloud."""
        data = {**LEGACY_DATA, **typed}
        if CONF_URL in typed:
            data.pop(CONF_SUPABASE_URL)
        entry = _v1_entry(migration_hass, data)

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert entry.version == CONFIG_ENTRY_VERSION
        assert entry.data == {
            CONF_CONTRACT_ACCEPTED: False,
            CONF_CONTRACT_VERSION: "1",
            CONF_CONTRACT_ACCEPTED_AT: ACCEPTED_AT,
            CONF_CONSENT_CATEGORIES: {},
        }
        assert fake_cloud.journal == []
        flows = migration_hass.config_entries.flow.async_progress()
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        await _unload_all(migration_hass)

    async def test_linus_address_spelled_differently_keeps_the_consent(
        self, migration_hass, fake_cloud
    ):
        data = {**LEGACY_DATA, CONF_SUPABASE_URL: SUPABASE_URL.upper() + "/"}
        entry = _v1_entry(migration_hass, data)

        assert await _setup(migration_hass, entry, fake_cloud, "timeout") is True

        assert entry.data[CONF_CONTRACT_ACCEPTED] is True
        await _unload_all(migration_hass)

    async def test_v1_entry_without_consent_sends_nothing_and_asks_again(
        self, migration_hass, fake_cloud
    ):
        """No consent: migrated, loaded, no request, consent reauth started."""
        data = {k: v for k, v in LEGACY_DATA.items() if not k.startswith("contract")}
        entry = _v1_entry(migration_hass, data)

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert entry.version == CONFIG_ENTRY_VERSION
        assert entry.data == {CONF_CONSENT_CATEGORIES: {}}
        assert fake_cloud.journal == []
        flows = migration_hass.config_entries.flow.async_progress()
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        await _unload_all(migration_hass)


class TestMinorMigration:
    """2.1 -> 2.2: the consent per data category (TK-996)."""

    def _v21_entry(self, hass: HomeAssistant, data: dict[str, Any]):
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=CONFIG_ENTRY_VERSION,
            minor_version=1,
            unique_id=HA_UUID,
            data=dict(data),
            options=dict(OPTIONS),
        )
        entry.add_to_hass(hass)
        return entry

    async def test_consented_entry_accepts_every_beta_category(
        self, migration_hass, fake_cloud
    ):
        data = {k: v for k, v in LEGACY_DATA.items() if k not in LEGACY_CREDENTIAL_KEYS}
        entry = self._v21_entry(migration_hass, data)

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert (entry.version, entry.minor_version) == (2, 2)
        assert entry.data == {**data, CONF_CONSENT_CATEGORIES: BETA_ACCEPTED}
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == ACCEPTED_AT
        assert entry.data[CONF_CONTRACT_VERSION] == "1"
        assert entry.options == OPTIONS
        assert migration_hass.config_entries.flow.async_progress() == []
        await _unload_all(migration_hass)

    async def test_entry_without_consent_accepts_no_category(
        self, migration_hass, fake_cloud
    ):
        entry = self._v21_entry(
            migration_hass,
            {CONF_CONTRACT_ACCEPTED: False, CONF_CONTRACT_ACCEPTED_AT: ACCEPTED_AT},
        )

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert entry.minor_version == 2
        assert entry.data[CONF_CONSENT_CATEGORIES] == {}
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == ACCEPTED_AT
        await _unload_all(migration_hass)

    async def test_categories_added_later_are_not_accepted_by_the_migration(
        self, migration_hass, fake_cloud, monkeypatch
    ):
        """The beta list is frozen: a category of the live registry is not in it."""
        const = _integration_module("const")
        monkeypatch.setattr(
            const,
            "CONSENT_CATEGORIES_REFUSABLE",
            (*const.CONSENT_CATEGORIES_REFUSABLE, "energy"),
        )
        data = {k: v for k, v in LEGACY_DATA.items() if k not in LEGACY_CREDENTIAL_KEYS}
        entry = self._v21_entry(migration_hass, data)

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        await _unload_all(migration_hass)

    async def test_v1_chain_reaches_2_2_without_reauth(
        self, migration_hass, fake_cloud
    ):
        entry = _v1_entry(migration_hass)

        assert await _setup(migration_hass, entry, fake_cloud, "ok") is True

        assert (entry.version, entry.minor_version) == (2, 2)
        assert entry.data[CONF_CONSENT_CATEGORIES] == BETA_ACCEPTED
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == ACCEPTED_AT
        assert migration_hass.config_entries.flow.async_progress() == []
        await _unload_all(migration_hass)


class TestMigrationConflicts:
    """Entries that cannot be migrated stay intact."""

    async def test_second_v1_entry_of_the_same_installation_is_kept_intact(
        self, migration_hass, fake_cloud, caplog
    ):
        hass = migration_hass
        first = _v1_entry(hass, title="Maison")
        second = _v1_entry(hass, title="Maison bis")

        caplog.set_level(logging.WARNING)
        # Setting the integration up loads every entry of the domain, in order
        assert await _setup(hass, first, fake_cloud, "ok") is True

        assert first.state is ConfigEntryState.LOADED
        assert second.state is ConfigEntryState.MIGRATION_ERROR
        assert second.version == 1
        assert second.data == LEGACY_DATA
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "not migrated" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "Maison bis" in warnings[0]
        await _unload_all(hass)

    async def test_entry_from_a_future_version_is_refused(
        self, migration_hass, fake_cloud
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, version=3, data={CONF_CONTRACT_ACCEPTED: True}
        )
        entry.add_to_hass(migration_hass)

        await _setup(migration_hass, entry, fake_cloud, "ok")

        assert entry.state is ConfigEntryState.MIGRATION_ERROR
        assert entry.version == 3
