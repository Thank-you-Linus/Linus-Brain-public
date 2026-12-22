"""
Tests of the link between the per-area devices and the main Linus Brain device.

Home Assistant deprecated the `via_device` key of DeviceInfo (warning from HA
2026.9, breaks in 2027.8.0). The area DeviceInfo carries no parent link any
more: the main device is created by async_setup_entry before the platforms,
and each area entity links its device through the registry
(utils/device_link.py).

Key responsibilities:
- Static guard (AC4): no module of the integration uses `via_device` as a
  DeviceInfo key, and the area DeviceInfo carries neither `via_device` nor
  `via_device_id`; it fails whatever the Home Assistant version of the CI
- Real setup (real registries, the harness of test_degraded_mode.py): every
  area device sits under the main device on a new install (AC2), an existing
  install keeps its devices and entities (AC3), an unlinked area device is
  repaired, and an area added after setup gets a linked device
- Contract of the helper: a missing main device or an unknown device raises
  HomeAssistantError and writes nothing to the registry
- Runtime guard (AC4): no warning mentioning `via_device` during setup
"""

import logging
import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from ..const import DOMAIN, get_area_device_info
from . import test_degraded_mode as harness

# Real-setup harness of test_degraded_mode.py, exposed to pytest in this module
fake_cloud = harness.fake_cloud
degraded_hass = harness.degraded_hass
config_entry = harness.config_entry
setup_entry = harness.setup_entry

COMPONENT_DIR = Path(__file__).resolve().parents[1]

# `via_device` used as a DeviceInfo key: dict literal key, keyword argument or
# Home Assistant's ATTR_VIA_DEVICE constant. `via_device_id` matches no form.
VIA_DEVICE_KEY = re.compile(
    r"""(["']via_device["']\s*:)|(\bvia_device\s*=)|(\bATTR_VIA_DEVICE\b)"""
)

SECOND_AREA_NAME = "Cuisine"
SECOND_AREA_ID = "cuisine"


def _via_device_offenders(text: str) -> list[int]:
    """Return the 1-based line numbers where `via_device` is used as a key."""
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if VIA_DEVICE_KEY.search(line)
    ]


def _main_device(hass: HomeAssistant, entry_id: str) -> dr.DeviceEntry:
    """Return the main Linus Brain device of the entry."""
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry_id)})
    assert device is not None, "main Linus Brain device not in the registry"
    return device


def _area_device(
    hass: HomeAssistant, entry_id: str, area_id: str
) -> dr.DeviceEntry | None:
    """Return the per-area Linus Brain device of the entry, if any."""
    return dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, f"{entry_id}_{area_id}")}
    )


def _area_devices(hass: HomeAssistant, entry_id: str) -> list[dr.DeviceEntry]:
    """Return every Linus Brain device of the entry except the main one."""
    return [
        device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        if (DOMAIN, entry_id) not in device.identifiers
    ]


def _create_main_device(hass: HomeAssistant, entry_id: str) -> dr.DeviceEntry:
    """Create the main device as an earlier version of the integration did."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, entry_id)},
        name="Linus Brain",
    )


def _create_area_device(
    hass: HomeAssistant, entry_id: str, area_id: str
) -> dr.DeviceEntry:
    """Create a per-area device, without any parent link."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, f"{entry_id}_{area_id}")},
        name=f"Linus Brain - {area_id}",
    )


def _assert_no_via_device_warning(caplog: pytest.LogCaptureFixture, when: str) -> None:
    """Fail on any WARNING or higher record that mentions via_device."""
    offenders = [
        (record.name, record.getMessage())
        for record in caplog.records
        if record.levelno >= logging.WARNING and "via_device" in record.getMessage()
    ]
    assert not offenders, f"via_device warnings {when}: {offenders}"


def _record_device_registry_events(hass: HomeAssistant) -> list[Event]:
    """Collect every device registry update fired from now on."""
    events: list[Event] = []
    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, events.append)
    return events


# ---------------------------------------------------------------------------
# Static guard (AC4)
# ---------------------------------------------------------------------------


class TestStaticGuard:
    """The deprecated key cannot come back, whatever the HA version of the CI."""

    def test_area_device_info_has_no_parent_key(self):
        """The area DeviceInfo carries neither via_device nor via_device_id."""
        info = get_area_device_info("entry-id", "salon", "Salon")

        assert "via_device" not in info
        assert "via_device_id" not in info

    def test_no_module_uses_via_device_as_device_info_key(self):
        """No module of the integration (tests excluded) uses the old key."""
        offenders = {
            str(path.relative_to(COMPONENT_DIR)): lines
            for path in sorted(COMPONENT_DIR.rglob("*.py"))
            if "tests" not in path.relative_to(COMPONENT_DIR).parts
            and (lines := _via_device_offenders(path.read_text(encoding="utf-8")))
        }

        assert not offenders, f"`via_device` used as a DeviceInfo key: {offenders}"

    @pytest.mark.parametrize(
        "line",
        [
            '"via_device": (DOMAIN, entry_id),',
            "'via_device' : (DOMAIN, entry_id)",
            "DeviceInfo(via_device=(DOMAIN, entry_id))",
            "{ATTR_VIA_DEVICE: (DOMAIN, entry_id)}",
        ],
    )
    def test_scanner_detects_the_old_key(self, line: str):
        """The scanner of the guard really catches both spellings."""
        assert _via_device_offenders(line) == [1]

    def test_scanner_ignores_via_device_id(self):
        """The current key, via_device_id, is not reported."""
        assert _via_device_offenders("update(device_id, via_device_id=parent.id)") == []


# ---------------------------------------------------------------------------
# Real setup
# ---------------------------------------------------------------------------


class TestAreaDevicesAfterSetup:
    """Area devices sit under the main device after a real setup."""

    async def test_new_install_links_every_area_device(
        self, degraded_hass, config_entry, setup_entry
    ):
        """AC2: each area device of the entry is a child of the main device."""
        assert await setup_entry("ok") is True

        main = _main_device(degraded_hass, config_entry.entry_id)
        area_devices = _area_devices(degraded_hass, config_entry.entry_id)

        assert area_devices, "no area device was created"
        assert _area_device(degraded_hass, config_entry.entry_id, harness.AREA_ID)
        for device in area_devices:
            assert device.via_device_id == main.id, device.name

    async def test_existing_install_keeps_its_devices_and_entities(
        self, degraded_hass, config_entry, setup_entry
    ):
        """AC3: same devices, same link, same entity, no duplicate."""
        entry_id = config_entry.entry_id
        device_reg = dr.async_get(degraded_hass)
        entity_reg = er.async_get(degraded_hass)

        main = _create_main_device(degraded_hass, entry_id)
        area = _create_area_device(degraded_hass, entry_id, harness.AREA_ID)
        device_reg.async_update_device(area.id, via_device_id=main.id)
        switch_id = entity_reg.async_get_entity_id(
            "switch", DOMAIN, harness.FEATURE_SWITCH_UNIQUE_ID
        )
        assert switch_id is not None
        entity_reg.async_update_entity(switch_id, device_id=area.id)
        devices_before = len(dr.async_entries_for_config_entry(device_reg, entry_id))

        assert await setup_entry("ok") is True

        assert _main_device(degraded_hass, entry_id).id == main.id
        area_after = _area_device(degraded_hass, entry_id, harness.AREA_ID)
        assert area_after is not None
        assert area_after.id == area.id
        assert area_after.via_device_id == main.id
        assert (
            len(dr.async_entries_for_config_entry(device_reg, entry_id))
            == devices_before
        )
        switch_entry = entity_reg.async_get(switch_id)
        assert switch_entry is not None
        assert switch_entry.device_id == area.id

    async def test_unlinked_area_device_is_repaired(
        self, degraded_hass, config_entry, setup_entry
    ):
        """An area device registered without parent is linked by the setup."""
        entry_id = config_entry.entry_id
        area = _create_area_device(degraded_hass, entry_id, harness.AREA_ID)
        assert area.via_device_id is None

        assert await setup_entry("ok") is True

        main = _main_device(degraded_hass, entry_id)
        area_after = _area_device(degraded_hass, entry_id, harness.AREA_ID)
        assert area_after is not None
        assert area_after.id == area.id
        assert area_after.via_device_id == main.id

    async def test_area_added_after_setup_gets_a_linked_device(
        self, degraded_hass, config_entry, setup_entry, caplog
    ):
        """A new area with a motion detector and a light is created linked."""
        caplog.set_level(logging.WARNING)
        assert await setup_entry("ok") is True
        entry_id = config_entry.entry_id
        assert _area_device(degraded_hass, entry_id, SECOND_AREA_ID) is None

        # The new detector and light belong to a device placed in the new area,
        # the way a Zigbee or MQTT integration registers them
        area = ar.async_get(degraded_hass).async_create(SECOND_AREA_NAME)
        assert area.id == SECOND_AREA_ID
        other_entry = MockConfigEntry(domain="test")
        other_entry.add_to_hass(degraded_hass)
        device_reg = dr.async_get(degraded_hass)
        hub = device_reg.async_get_or_create(
            config_entry_id=other_entry.entry_id,
            identifiers={("test", "cuisine_hub")},
        )
        device_reg.async_update_device(hub.id, area_id=SECOND_AREA_ID)

        degraded_hass.states.async_set(
            "binary_sensor.cuisine_motion", "off", {"device_class": "motion"}
        )
        degraded_hass.states.async_set("light.cuisine_lamp", "off")
        entity_reg = er.async_get(degraded_hass)
        for domain, unique_id, device_class in (
            ("binary_sensor", "cuisine_motion", "motion"),
            ("light", "cuisine_lamp", None),
        ):
            entity_reg.async_get_or_create(
                domain,
                "test",
                unique_id,
                suggested_object_id=unique_id,
                original_device_class=device_class,
                device_id=hub.id,
            )
        await degraded_hass.async_block_till_done()

        new_device = _area_device(degraded_hass, entry_id, SECOND_AREA_ID)
        assert new_device is not None, "no device created for the new area"
        assert new_device.via_device_id == _main_device(degraded_hass, entry_id).id
        _assert_no_via_device_warning(caplog, "on the dynamic path")

    async def test_setup_logs_no_via_device_warning(
        self, degraded_hass, config_entry, setup_entry, caplog
    ):
        """AC4 at runtime: no warning mentioning via_device during setup."""
        caplog.set_level(logging.WARNING)

        assert await setup_entry("ok") is True

        _assert_no_via_device_warning(caplog, "during setup")


# ---------------------------------------------------------------------------
# Contract of the helper
# ---------------------------------------------------------------------------


class TestLinkHelperContract:
    """A missing main device or area device is a contract violation."""

    @pytest.fixture
    def entry(self, hass: HomeAssistant) -> MockConfigEntry:
        """A Linus Brain config entry, without any device."""
        entry = MockConfigEntry(domain=DOMAIN, data={})
        entry.add_to_hass(hass)
        return entry

    async def test_missing_main_device_raises_and_writes_nothing(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        """Without the main device the helper raises, the area device is left."""
        from ..utils.device_link import async_link_to_integration_device

        area = _create_area_device(hass, entry.entry_id, "salon")
        events = _record_device_registry_events(hass)

        with pytest.raises(HomeAssistantError, match="main device missing"):
            async_link_to_integration_device(hass, entry.entry_id, area.id)
        await hass.async_block_till_done()

        assert events == []
        device = dr.async_get(hass).async_get(area.id)
        assert device is not None
        assert device.via_device_id is None

    @pytest.mark.parametrize("device_id", ["unknown-device-id", None])
    async def test_unknown_device_raises_and_writes_nothing(
        self, hass: HomeAssistant, entry: MockConfigEntry, device_id: Any
    ):
        """An unknown device, or an entity without device, raises."""
        from ..utils.device_link import async_link_to_integration_device

        _create_main_device(hass, entry.entry_id)
        events = _record_device_registry_events(hass)

        with pytest.raises(HomeAssistantError):
            async_link_to_integration_device(hass, entry.entry_id, device_id)
        await hass.async_block_till_done()

        assert events == []

    async def test_already_linked_device_is_not_written_again(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        """Idempotence: a restart writes nothing to the registry."""
        from ..utils.device_link import async_link_to_integration_device

        main = _create_main_device(hass, entry.entry_id)
        area = _create_area_device(hass, entry.entry_id, "salon")
        async_link_to_integration_device(hass, entry.entry_id, area.id)
        await hass.async_block_till_done()
        device = dr.async_get(hass).async_get(area.id)
        assert device is not None
        assert device.via_device_id == main.id

        events = _record_device_registry_events(hass)
        async_link_to_integration_device(hass, entry.entry_id, area.id)
        await hass.async_block_till_done()

        assert events == []
