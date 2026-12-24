"""
Every key the tester guides cite exists on the real integration (TK-985).

GUIDE-TESTEUR.md and TESTER-GUIDE.md name entities, options and one state
attribute by their key; tests/release/test_public_texts.py checks that each
guide cites exactly the keys of tester_guide_keys.py and that they exist in the
translations. This module proves them through the production paths.

Key responsibilities:
- The entry set up through hass.config_entries.async_setup, against the fake
  cloud of test_degraded_mode.py (one area with a light, a motion and a lux
  sensor), registers an entity of each cited translation_key on its platform:
  the per-area switch and brightness, the activity sensor, the dark threshold
  sensor (fed by the cloud insight the fake cloud serves), the diagnostics
- cloud_health carries instance_id among its state attributes
- The options flow `init` step opened by hass.config_entries.options.async_init
  exposes the cited options; the consent step of a new flow exposes the cited
  consent field
- The expected keys are imported from tester_guide_keys.py, never copied; a key
  absent from the integration is reported by the same functions
"""

from typing import Any

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from . import test_degraded_mode as dm
from .tester_guide_keys import (
    CONSENT_KEYS,
    ENTITY_KEYS,
    OPTION_KEYS,
    STATE_ATTRIBUTES,
)

degraded_hass = dm.degraded_hass
config_entry = dm.config_entry
setup_entry = dm.setup_entry
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors


def _missing_entity_keys(
    hass: HomeAssistant, entry_id: str, expected: dict[str, tuple[str, ...]]
) -> list[str]:
    """`platform.translation_key` of expected with no registered entity."""
    registered = {
        (entity.domain, entity.translation_key)
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }
    return sorted(
        f"{platform}.{key}"
        for platform, keys in expected.items()
        for key in keys
        if (platform, key) not in registered
    )


def _missing_state_attributes(
    hass: HomeAssistant, entry_id: str, expected: dict[str, str]
) -> list[str]:
    """Attributes of expected absent from the state of the sensor that carries them."""
    by_key = {
        entity.translation_key: entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if entity.domain == "sensor"
    }
    missing = []
    for attribute, sensor_key in expected.items():
        state = hass.states.get(by_key.get(sensor_key, ""))
        if state is None or attribute not in state.attributes:
            missing.append(attribute)
    return sorted(missing)


def _missing_fields(result: dict[str, Any], expected: tuple[str, ...]) -> list[str]:
    """Fields of expected absent from the schema of a flow form."""
    assert result["type"] is FlowResultType.FORM
    fields = {str(marker) for marker in result["data_schema"].schema}
    return sorted(set(expected) - fields)


class TestTheGuideKeysExist:
    """The real setup creates what the guides tell testers to look for."""

    async def test_every_cited_entity_is_registered(
        self, degraded_hass, config_entry, setup_entry, assert_no_unexpected_errors
    ):
        assert await setup_entry("ok") is True
        assert not _missing_entity_keys(
            degraded_hass, config_entry.entry_id, ENTITY_KEYS
        )
        assert_no_unexpected_errors()

    async def test_cloud_health_carries_the_cited_attributes(
        self, degraded_hass, config_entry, setup_entry, assert_no_unexpected_errors
    ):
        assert await setup_entry("ok") is True
        assert not _missing_state_attributes(
            degraded_hass, config_entry.entry_id, STATE_ATTRIBUTES
        )
        assert_no_unexpected_errors()

    async def test_the_options_step_exposes_the_cited_options(
        self, degraded_hass, config_entry, setup_entry, assert_no_unexpected_errors
    ):
        assert await setup_entry("ok") is True
        result = await degraded_hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        assert result["step_id"] == "init"
        assert not _missing_fields(result, OPTION_KEYS)
        assert_no_unexpected_errors()

    async def test_a_missing_key_is_caught(
        self, degraded_hass, config_entry, setup_entry
    ):
        """Negative case: an invented key is reported by the same functions."""
        assert await setup_entry("ok") is True
        entry_id = config_entry.entry_id
        assert _missing_entity_keys(
            degraded_hass, entry_id, {**ENTITY_KEYS, "sensor": ("nonexistent_key",)}
        ) == ["sensor.nonexistent_key"]
        assert _missing_state_attributes(
            degraded_hass, entry_id, {"nonexistent_key": "cloud_health"}
        ) == ["nonexistent_key"]
        result = await degraded_hass.config_entries.options.async_init(entry_id)
        assert _missing_fields(result, (*OPTION_KEYS, "nonexistent_key")) == [
            "nonexistent_key"
        ]


class TestTheConsentKeyExists:
    """The consent form of a new installation exposes the cited field."""

    @pytest.fixture(autouse=True)
    def _expose_repo_integration(self, enable_custom_integrations):
        import custom_components

        root = str(dm.REPO_ROOT / "custom_components")
        if root not in custom_components.__path__:
            custom_components.__path__.append(root)

    async def test_the_consent_step_exposes_the_cited_field(self, hass):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["step_id"] == "consent"
        assert not _missing_fields(result, CONSENT_KEYS)
        assert _missing_fields(result, (*CONSENT_KEYS, "nonexistent_key")) == [
            "nonexistent_key"
        ]
