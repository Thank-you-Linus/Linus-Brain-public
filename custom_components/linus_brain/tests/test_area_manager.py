"""
Unit tests for AreaManager.

Tests the area management logic including:
- Entity discovery and grouping by area
- Presence detection capabilities
- Environmental state (illuminance, temperature, humidity, sun elevation)
- Area eligibility checks (tracking, light automation)
- Entity queries by area
"""

import asyncio
import copy
import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest
from homeassistant.core import State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..const import (
    BRIGHT_MARGIN_LUX,
    BRIGHT_OFF_SETTLE_SECONDS,
    CONF_DARK_LUX_THRESHOLD,
    CONF_USE_SUN_ELEVATION,
    DEFAULT_AUTOLIGHT_APP,
)
from ..sensor import LinusAreaContextSensor, LinusInsightSensor
from ..utils import rule_engine as rule_engine_module
from ..utils.app_storage import AppStorage
from ..utils.area_manager import AreaManager
from ..utils.condition_evaluator import ConditionEvaluator
from ..utils.entity_resolver import EntityResolver
from ..utils.rule_engine import RuleEngine


@pytest.fixture
def hass(mock_states):
    """Mock Home Assistant instance backed by the shared state machine stub.

    ``mock_states`` is populated by ``mock_registry_entry_factory`` (conftest),
    so every mocked entity has a real state and survives the entity-filtering
    contract of ``area_manager.py``. Tests are free to replace
    ``hass.states.get`` with their own stub to shape a specific scenario.
    """
    hass_mock = MagicMock()
    hass_mock.states = mock_states
    return hass_mock


@pytest.fixture
def area_registry_mock():
    """Mock area registry with test areas."""
    registry = MagicMock(spec=ar.AreaRegistry)

    living_room = MagicMock()
    living_room.id = "living_room"
    living_room.name = "Living Room"
    living_room.temperature_entity_id = None
    living_room.humidity_entity_id = None

    bedroom = MagicMock()
    bedroom.id = "bedroom"
    bedroom.name = "Bedroom"
    bedroom.temperature_entity_id = "sensor.bedroom_temperature"
    bedroom.humidity_entity_id = "sensor.bedroom_humidity"

    kitchen = MagicMock()
    kitchen.id = "kitchen"
    kitchen.name = "Kitchen"
    kitchen.temperature_entity_id = None
    kitchen.humidity_entity_id = None

    registry.async_get_area = MagicMock(
        side_effect=lambda area_id: {
            "living_room": living_room,
            "bedroom": bedroom,
            "kitchen": kitchen,
        }.get(area_id)
    )

    registry.async_list_areas = MagicMock(return_value=[living_room, bedroom, kitchen])

    return registry


@pytest.fixture
def entity_registry_mock(mock_registry_entry_factory):
    """Mock entity registry with test entities.

    Entries are built by the shared ``mock_registry_entry_factory`` fixture so
    they satisfy the "CRITICAL PATTERN - Entity Filtering" contract of
    ``area_manager.py`` (``disabled_by`` / ``platform`` set, state registered).
    """
    registry = MagicMock(spec=er.EntityRegistry)

    specs = [
        ("binary_sensor.living_room_motion", "living_room", "motion"),
        ("binary_sensor.living_room_presence", "living_room", "presence"),
        ("sensor.living_room_illuminance", "living_room", "illuminance"),
        ("light.living_room", "living_room", None),
        ("media_player.living_room_tv", "living_room", None),
        ("binary_sensor.bedroom_motion", "bedroom", "motion"),
        ("sensor.bedroom_temperature", "bedroom", "temperature"),
        ("sensor.bedroom_humidity", "bedroom", "humidity"),
        ("light.bedroom", "bedroom", None),
        ("sensor.kitchen_temperature", "kitchen", "temperature"),
        ("light.kitchen", "kitchen", None),
    ]

    entities = {
        entity_id: mock_registry_entry_factory(
            entity_id, area_id=area_id, original_device_class=device_class
        )
        for entity_id, area_id, device_class in specs
    }

    type(registry).entities = PropertyMock(return_value=entities)
    registry.async_get = MagicMock(
        side_effect=lambda entity_id: entities.get(entity_id)
    )

    return registry


@pytest.fixture
def device_registry_mock():
    """Mock device registry."""
    registry = MagicMock(spec=dr.DeviceRegistry)
    registry.async_get = MagicMock(return_value=None)
    return registry


@pytest.fixture
def area_manager(
    hass, area_registry_mock, entity_registry_mock, device_registry_mock, monkeypatch
):
    """Create AreaManager instance with mocked registries."""
    monkeypatch.setattr(
        "homeassistant.helpers.area_registry.async_get", lambda h: area_registry_mock
    )
    monkeypatch.setattr(
        "homeassistant.helpers.entity_registry.async_get",
        lambda h: entity_registry_mock,
    )
    monkeypatch.setattr(
        "homeassistant.helpers.device_registry.async_get",
        lambda h: device_registry_mock,
    )

    return AreaManager(hass)


class TestAreaManagerEntityDiscovery:
    """Test entity discovery and grouping."""

    def test_get_monitored_entities_groups_by_area(self, area_manager):
        """Test that monitored entities are correctly grouped by area."""
        result = area_manager._get_monitored_entities()

        assert "living_room" in result
        assert "bedroom" in result

        living_room_entities = result["living_room"]
        assert "binary_sensor.living_room_motion" in living_room_entities
        assert "binary_sensor.living_room_presence" in living_room_entities
        assert "sensor.living_room_illuminance" in living_room_entities
        assert "media_player.living_room_tv" in living_room_entities

        bedroom_entities = result["bedroom"]
        assert "binary_sensor.bedroom_motion" in bedroom_entities

    def test_get_monitored_entities_excludes_lights(self, area_manager):
        """Test that light entities are not included in monitored entities."""
        result = area_manager._get_monitored_entities()

        living_room_entities = result["living_room"]
        assert "light.living_room" not in living_room_entities

        bedroom_entities = result["bedroom"]
        assert "light.bedroom" not in bedroom_entities

    def test_get_monitored_entities_filters_by_device_class(self, area_manager):
        """Test that only entities with correct device class are included."""
        result = area_manager._get_monitored_entities()

        living_room_entities = result["living_room"]

        assert "binary_sensor.living_room_motion" in living_room_entities
        assert "binary_sensor.living_room_presence" in living_room_entities


class TestAreaManagerPresenceDetection:
    """Test presence detection capabilities."""

    def test_has_presence_detection_returns_true_for_area_with_motion(
        self, area_manager
    ):
        """Test that area with motion sensor has presence detection."""
        assert area_manager.has_presence_detection("living_room") is True
        assert area_manager.has_presence_detection("bedroom") is True

    def test_has_presence_detection_returns_false_for_area_without_sensors(
        self, area_manager
    ):
        """Test that area without presence sensors returns False."""
        assert area_manager.has_presence_detection("kitchen") is False

    def test_get_area_presence_binary_returns_true_when_motion_active(
        self, area_manager, hass
    ):
        """Test binary presence detection with active motion sensor."""
        motion_state = State("binary_sensor.living_room_motion", "on")
        hass.states.get = MagicMock(return_value=motion_state)

        result = area_manager.get_area_presence_binary("living_room")
        assert result["presence_detected"] is True
        assert "binary_sensor.living_room_motion" in result["detection_reasons"]

    def test_get_area_presence_binary_returns_false_when_no_motion(
        self, area_manager, hass
    ):
        """Test binary presence detection with inactive sensors."""
        motion_state = State("binary_sensor.living_room_motion", "off")
        hass.states.get = MagicMock(return_value=motion_state)

        result = area_manager.get_area_presence_binary("living_room")
        assert result["presence_detected"] is False
        assert len(result["detection_reasons"]) == 0

    def test_get_area_presence_binary_checks_multiple_sensors(self, area_manager, hass):
        """Test that binary presence checks all presence sensors."""

        def get_state(entity_id):
            states = {
                "binary_sensor.living_room_motion": State(
                    "binary_sensor.living_room_motion", "off"
                ),
                "binary_sensor.living_room_presence": State(
                    "binary_sensor.living_room_presence", "on"
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_presence_binary("living_room")
        assert result["presence_detected"] is True
        assert "binary_sensor.living_room_presence" in result["detection_reasons"]


class TestAreaManagerEnvironmentalState:
    """Test environmental state readings."""

    def test_get_area_illuminance_returns_lux_value(self, area_manager, hass):
        """Test getting illuminance from area sensor."""
        lux_state = State(
            "sensor.living_room_illuminance",
            "50.5",
            attributes={"device_class": "illuminance"},
        )
        hass.states.get = MagicMock(return_value=lux_state)

        result = area_manager.get_area_illuminance("living_room")
        assert result == 50.5

    def test_get_area_illuminance_returns_none_when_no_sensor(self, area_manager, hass):
        """Test illuminance returns None when no sensor available."""
        hass.states.get = MagicMock(return_value=None)

        result = area_manager.get_area_illuminance("bedroom")
        assert result is None

    def test_get_area_illuminance_averages_multiple_sensors(
        self, mock_registry_entry_factory, area_manager, entity_registry_mock, hass
    ):
        """Test that illuminance averages values from multiple sensors."""
        entities = entity_registry_mock.entities.copy()
        entities["sensor.living_room_illuminance_2"] = mock_registry_entry_factory(
            "sensor.living_room_illuminance_2",
            area_id="living_room",
            original_device_class="illuminance",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "50",
                    attributes={"device_class": "illuminance"},
                ),
                "sensor.living_room_illuminance_2": State(
                    "sensor.living_room_illuminance_2",
                    "100",
                    attributes={"device_class": "illuminance"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_illuminance("living_room")
        assert result == 75.0

    def test_get_sun_elevation_returns_degrees(self, area_manager, hass):
        """Test getting sun elevation angle."""
        sun_state = State("sun.sun", "above_horizon", attributes={"elevation": 45.5})
        hass.states.get = MagicMock(return_value=sun_state)

        result = area_manager.get_sun_elevation()
        assert result == 45.5

    def test_get_sun_elevation_returns_none_when_unavailable(self, area_manager, hass):
        """Test sun elevation returns None when sun entity unavailable."""
        hass.states.get = MagicMock(return_value=None)

        result = area_manager.get_sun_elevation()
        assert result is None

    def test_get_area_temperature_uses_configured_sensor(self, area_manager, hass):
        """Test that configured temperature sensor takes priority."""
        temp_state = State(
            "sensor.bedroom_temperature",
            "22.5",
            attributes={"device_class": "temperature"},
        )
        hass.states.get = MagicMock(return_value=temp_state)

        result = area_manager.get_area_temperature("bedroom")
        assert result == 22.5

    def test_get_area_temperature_averages_when_no_configured_sensor(
        self, area_manager, hass
    ):
        """Test that temperature returns None when area has no temperature sensors in MONITORED_DOMAINS."""
        result = area_manager.get_area_temperature("kitchen")
        assert result is None

    def test_get_area_humidity_uses_configured_sensor(self, area_manager, hass):
        """Test that configured humidity sensor takes priority."""
        humidity_state = State(
            "sensor.bedroom_humidity", "65.5", attributes={"device_class": "humidity"}
        )
        hass.states.get = MagicMock(return_value=humidity_state)

        result = area_manager.get_area_humidity("bedroom")
        assert result == 65.5

    def test_get_area_environmental_state_computes_is_dark(self, area_manager, hass):
        """Test that is_dark is True when illuminance < 20 or sun < 3."""

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "15",
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "below_horizon", attributes={"elevation": -10}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state("living_room")
        assert result["is_dark"] is True
        assert result["illuminance"] == 15.0
        assert result["sun_elevation"] == -10.0

    def test_get_area_environmental_state_uses_insights_dark_threshold(
        self, area_manager, hass
    ):
        """Test that is_dark uses the cloud insight threshold when instance_id is given."""
        # Set up mock insights manager
        mock_insights = MagicMock()
        mock_insights.get_insight = MagicMock(
            return_value={"value": {"threshold": 30.0}}
        )
        area_manager._insights_manager = mock_insights

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "25",  # Between default (20) and custom (30)
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 15}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state(
            "living_room", instance_id="test_instance"
        )

        # With custom threshold of 30, lux=25 should be dark
        assert result["is_dark"] is True
        assert result["illuminance"] == 25.0

        # Verify insights manager was called
        mock_insights.get_insight.assert_called()

    def test_get_area_environmental_state_falls_back_to_defaults_when_no_insights(
        self, area_manager, hass
    ):
        """Test that default thresholds are used when insights return None."""
        # Set up mock insights manager that returns None
        mock_insights = MagicMock()
        mock_insights.get_insight = MagicMock(return_value=None)
        area_manager._insights_manager = mock_insights

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "15",  # Below default dark threshold (20)
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 5}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state(
            "living_room", instance_id="test_instance"
        )

        # Should use default threshold (20.0)
        assert result["is_dark"] is True
        assert result["illuminance"] == 15.0

    def test_get_area_environmental_state_works_without_insights_manager(
        self, area_manager, hass
    ):
        """Test that environmental state works without insights manager."""
        # No insights manager set
        area_manager._insights_manager = None

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "600",  # Above default bright threshold (500)
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 45}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state(
            "living_room", instance_id="test_instance"
        )

        # Should use default thresholds
        assert result["is_dark"] is False
        assert result["illuminance"] == 600.0

    def test_get_area_environmental_state_works_without_instance_id(
        self, area_manager, hass
    ):
        """Test that environmental state falls back to defaults without instance_id."""
        # Set up insights manager but don't provide instance_id
        mock_insights = MagicMock()
        area_manager._insights_manager = mock_insights

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "10",
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "below_horizon", attributes={"elevation": -5}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        # Call without instance_id
        result = area_manager.get_area_environmental_state("living_room")

        # Should use default thresholds and NOT call insights manager
        assert result["is_dark"] is True
        mock_insights.get_insight.assert_not_called()


class TestDarknessDecisionMatchesPromise:
    """The darkness decision is the one PROMESSE.md / PROMISE.md describe.

    Called like the lighting callers do (no instance_id): an area with an
    illuminance sensor is dark below the darkness threshold option (and bright
    again only above that threshold + 130 lx, see TestDarkStateDeadBand), or when
    the sun is under 3 degrees if the sun elevation option is on; an area without
    one depends on the sun alone, and is never dark with the option off.
    """

    @staticmethod
    def _configure(
        area_manager,
        hass,
        *,
        lux: float | None,
        sun: float,
        threshold: float,
        use_sun: bool,
        light: str | None = None,
    ) -> None:
        """Set the options and the illuminance / sun states.

        ``light`` is the state of every light of the registry; None leaves them
        without a state, so the areas have no light at all.
        """
        entry = MagicMock()
        entry.options = {
            CONF_DARK_LUX_THRESHOLD: threshold,
            CONF_USE_SUN_ELEVATION: use_sun,
        }
        area_manager._config_entry = entry

        states = {
            "sun.sun": State(
                "sun.sun",
                "above_horizon" if sun > 0 else "below_horizon",
                attributes={"elevation": sun},
            ),
        }
        if lux is not None:
            states["sensor.living_room_illuminance"] = State(
                "sensor.living_room_illuminance",
                str(lux),
                attributes={"device_class": "illuminance"},
            )
        if light is not None:
            for entity_id in ("light.living_room", "light.bedroom", "light.kitchen"):
                states[entity_id] = State(entity_id, light)
        hass.states.get = MagicMock(side_effect=states.get)

    @pytest.mark.parametrize(
        ("area_id", "lux", "sun", "use_sun", "expected"),
        [
            pytest.param("living_room", 30, 1, True, True, id="sun-below-3"),
            pytest.param("living_room", 30, 10, True, False, id="lux-and-sun-high"),
            pytest.param("living_room", 10, 10, True, True, id="lux-below-threshold"),
            pytest.param("living_room", 30, 1, False, False, id="sun-option-off"),
            pytest.param("bedroom", None, 1, True, True, id="no-sensor-sun-below-3"),
            pytest.param("bedroom", None, 10, True, False, id="no-sensor-sun-high"),
            pytest.param("bedroom", None, 1, False, False, id="no-sensor-option-off"),
            pytest.param(
                "bedroom", None, -10, False, False, id="no-sensor-option-off-night"
            ),
        ],
    )
    def test_is_dark_follows_the_promise(
        self, area_manager, hass, area_id, lux, sun, use_sun, expected
    ):
        """Threshold 20 lx; each case is one sentence of the promise."""
        self._configure(
            area_manager, hass, lux=lux, sun=sun, threshold=20, use_sun=use_sun
        )

        result = area_manager.get_area_environmental_state(area_id)

        assert result["is_dark"] is expected

    async def test_lighting_condition_uses_the_option_not_the_cloud(
        self, area_manager, hass
    ):
        """The lighting condition path reads the option and never the insight."""
        insights = MagicMock()
        insights.get_insight = MagicMock(return_value={"value": {"threshold": 20.0}})
        area_manager._insights_manager = insights
        self._configure(area_manager, hass, lux=30, sun=10, threshold=50, use_sun=False)
        evaluator = ConditionEvaluator(hass, EntityResolver(hass), None, area_manager)

        result = await evaluator.evaluate_conditions(
            [
                {
                    "condition": "area_state",
                    "area_id": "living_room",
                    "attribute": "is_dark",
                }
            ],
            "living_room",
        )

        assert result is True
        insights.get_insight.assert_not_called()

    def test_activity_sensor_is_dark_uses_the_option(self, area_manager, hass):
        """The activity entity's is_dark matches the lighting decision."""
        insights = MagicMock()
        insights.get_insight = MagicMock(return_value={"value": {"threshold": 20.0}})
        insights.get_all_insights_for_area = MagicMock(return_value={})
        area_manager._insights_manager = insights
        self._configure(area_manager, hass, lux=30, sun=10, threshold=50, use_sun=False)
        coordinator = MagicMock()
        coordinator.instance_id = "instance-1"
        coordinator.data = {}
        coordinator.active_presence_entities = {}
        tracker = MagicMock()
        tracker.get_activity = MagicMock(return_value="occupied")
        tracker.get_time_until_state_loss = MagicMock(return_value=None)
        tracker.get_configured_timeouts = MagicMock(return_value={})
        entry = MagicMock()
        entry.entry_id = "entry-1"

        sensor = LinusAreaContextSensor(
            coordinator,
            area_manager,
            tracker,
            insights,
            None,
            "living_room",
            "Living Room",
            entry,
        )

        assert sensor.extra_state_attributes["is_dark"] is True
        insights.get_insight.assert_not_called()


def _default_app_with_patched_delay():
    """A copy of DEFAULT_AUTOLIGHT_APP whose exit delay is the module constant.

    The engine scenarios patch ENVIRONMENTAL_EXIT_DELAY_SECONDS (no_exit_delay,
    DELAY); the default app's exit_delay_seconds (issue #50) would win over it.
    Any scenario that serves its own app starts from this copy.
    """
    app = copy.deepcopy(DEFAULT_AUTOLIGHT_APP)
    app.pop("exit_delay_seconds", None)
    return app


def _read(area_manager, hass, lux, *, threshold=20, area_id="living_room", light="on"):
    """Configure one illuminance reading (sun ignored) and return the state.

    The lights are on by default: the dead band applies only then.
    """
    TestDarknessDecisionMatchesPromise._configure(
        area_manager,
        hass,
        lux=lux,
        sun=10,
        threshold=threshold,
        use_sun=False,
        light=light,
    )
    return area_manager.get_area_environmental_state(area_id)


class TestDarkStateDeadBand:
    """The dark state keeps a memory between two limits (issue #4).

    While a light of the area is on: dark below the darkness threshold, bright
    only above that threshold + BRIGHT_MARGIN_LUX, unchanged in between, and kept
    per area: the lamps' own light reaching the sensor cannot flip it back and
    forth.
    """

    def test_margin_is_130_lux(self):
        """An internal constant, not an option: 150 lx with the default 20 lx."""
        assert BRIGHT_MARGIN_LUX == 130

    @pytest.mark.parametrize(
        ("lux", "expected"),
        [
            pytest.param(10, True, id="below-dark-threshold"),
            pytest.param(20, False, id="at-dark-threshold"),
            pytest.param(100, False, id="inside-band"),
            pytest.param(150, False, id="at-bright-threshold"),
            pytest.param(200, False, id="above-bright-threshold"),
        ],
    )
    def test_first_reading(self, area_manager, hass, lux, expected):
        """With no memory yet, only a reading below the threshold is dark."""
        assert _read(area_manager, hass, lux)["is_dark"] is expected

    def test_state_is_kept_inside_the_band(self, area_manager, hass):
        """Inside the band the previous state stays, in both directions."""
        readings = [
            (10, True),
            (100, True),
            (150, True),
            (151, False),
            (100, False),
            (20, False),
            (19, True),
        ]

        observed = [
            (lux, _read(area_manager, hass, lux)["is_dark"]) for lux, _ in readings
        ]

        assert observed == readings

    def test_limits_follow_the_option(self, area_manager, hass):
        """The bright limit is the option + 130 lx, and both are returned."""
        result = _read(area_manager, hass, 10, threshold=50)

        assert result["dark_threshold"] == 50
        assert result["bright_threshold"] == 180
        assert _read(area_manager, hass, 180, threshold=50)["is_dark"] is True
        assert _read(area_manager, hass, 181, threshold=50)["is_dark"] is False

    def test_memory_is_per_area(self, area_manager, hass, monkeypatch):
        """The same reading inside the band keeps each area in its own state."""
        lux = {"living_room": 10.0, "kitchen": 100.0}
        TestDarknessDecisionMatchesPromise._configure(
            area_manager,
            hass,
            lux=None,
            sun=10,
            threshold=20,
            use_sun=False,
            light="on",
        )
        monkeypatch.setattr(
            area_manager, "get_area_illuminance", lambda area_id: lux[area_id]
        )

        assert area_manager.get_area_environmental_state("living_room")["is_dark"]
        assert not area_manager.get_area_environmental_state("kitchen")["is_dark"]

        lux["living_room"] = 100.0  # both areas inside the band now

        assert area_manager.get_area_environmental_state("living_room")["is_dark"]
        assert not area_manager.get_area_environmental_state("kitchen")["is_dark"]


class TestDarkStateWithEveryLightOff:
    """No light on, no lamp can light the sensor: one threshold (2026-11-09).

    Julien's decision on issue #4: the dead band applies only while at least one
    light of the area is on. With every light off, is_dark is reading < dark
    threshold, the behaviour before the band, and the memory follows it.
    """

    @pytest.mark.parametrize("lux", [30, 60, 120])
    def test_dim_room_with_the_lights_off_is_not_dark(self, area_manager, hass, lux):
        """A dim room at 30-120 lx is not dark, even after a dark reading."""
        assert _read(area_manager, hass, 10, light="off")["is_dark"] is True

        assert _read(area_manager, hass, lux, light="off")["is_dark"] is False

    @pytest.mark.parametrize("lux", [30, 60, 120])
    def test_same_reading_with_a_light_on_stays_dark(self, area_manager, hass, lux):
        """The same reading with a light on is the lamps: the area stays dark."""
        assert _read(area_manager, hass, 10, light="on")["is_dark"] is True

        assert _read(area_manager, hass, lux, light="on")["is_dark"] is True

    @pytest.mark.parametrize("state", ["off", "unavailable", "unknown"])
    def test_a_light_that_is_not_on_counts_as_off(self, area_manager, hass, state):
        """An unavailable light cannot be trusted to light the sensor."""
        _read(area_manager, hass, 10, light=state)

        result = _read(area_manager, hass, 100, light=state)

        assert result["is_dark"] is False
        assert result["bright_threshold"] == result["dark_threshold"] == 20

    def test_lights_off_update_the_memory(self, area_manager, hass):
        """The single threshold writes the remembered state the band then keeps."""
        assert _read(area_manager, hass, 10, light="on")["is_dark"] is True
        assert _read(area_manager, hass, 100, light="on")["is_dark"] is True

        # Every light off: 100 lx is the room itself, not dark, and remembered
        assert _read(area_manager, hass, 100, light="off")["is_dark"] is False
        # A light back on inside the band keeps that remembered state
        assert _read(area_manager, hass, 100, light="on")["is_dark"] is False

    def test_limits_show_the_band_only_with_a_light_on(self, area_manager, hass):
        """bright_threshold is the applied limit: the threshold alone, lights off."""
        assert _read(area_manager, hass, 100, light="on")["bright_threshold"] == 150
        assert _read(area_manager, hass, 100, light="off")["bright_threshold"] == 20

    def test_area_without_light_uses_one_threshold(self, area_manager, hass):
        """An area with no light entity at all behaves as before the band."""
        _read(area_manager, hass, 10, light=None)

        assert _read(area_manager, hass, 100, light=None)["is_dark"] is False


class TestBrightOffSuspension:
    """Brightness stops turning the lights off until the area is empty (issue #4)."""

    def test_suspension_forces_dark_until_released(self, area_manager, hass):
        """Suspended, any reading is dark; released, the dead band decides again."""
        assert _read(area_manager, hass, 10)["bright_off_suspended"] is False

        area_manager.suspend_bright_off("living_room")
        result = _read(area_manager, hass, 500)

        assert result["is_dark"] is True
        assert result["bright_off_suspended"] is True
        assert area_manager.is_bright_off_suspended("living_room")

        area_manager.release_bright_off_suspension("living_room")

        assert not area_manager.is_bright_off_suspended("living_room")
        # Still dark inside the band: the suspension left the area dark
        assert _read(area_manager, hass, 100)["is_dark"] is True
        result = _read(area_manager, hass, 500)
        assert result["is_dark"] is False
        assert result["bright_off_suspended"] is False

    def test_suspension_holds_only_while_a_light_is_on(self, area_manager, hass):
        """Every light off: no lamp lights the sensor, the threshold decides again.

        A suspension says the lamps light the sensor; with every light off (turned
        off by hand, say) the reading is the room itself, as the 2026-11-09
        decision has it. The suspension stays, and holds again once a light is on.
        """
        area_manager.suspend_bright_off("living_room")

        assert _read(area_manager, hass, 500, light="off")["is_dark"] is False
        assert _read(area_manager, hass, 10, light="off")["is_dark"] is True
        assert area_manager.is_bright_off_suspended("living_room")
        assert _read(area_manager, hass, 500, light="on")["is_dark"] is True

    def test_suspension_is_per_area(self, area_manager):
        """Suspending one area leaves the others alone."""
        area_manager.suspend_bright_off("living_room")

        assert area_manager.is_bright_off_suspended("living_room")
        assert not area_manager.is_bright_off_suspended("kitchen")

    def test_release_without_suspension_is_harmless(self, area_manager):
        """An empty area that was never suspended releases nothing."""
        area_manager.release_bright_off_suspension("living_room")

        assert not area_manager.is_bright_off_suspended("living_room")


class TestLightingSettingsFromTheApp:
    """The margin and the exit delay come from the automatic lighting app (issue #50).

    Cloud, then cache, then DEFAULT_AUTOLIGHT_APP: all reach the area manager as
    the stored app. Without a usable value, today's 130 lx and 300 s apply.
    """

    @staticmethod
    def _with_app(area_manager, app):
        storage = MagicMock()
        storage.get_apps = MagicMock(
            return_value={} if app is None else {"automatic_lighting": app}
        )
        storage.get_app = MagicMock(side_effect=AssertionError("get_app injects"))
        area_manager._app_storage = storage
        return storage

    def test_without_app_storage_today_values(self, area_manager, hass):
        area_manager._app_storage = None
        result = _read(area_manager, hass, 10)

        assert result["bright_threshold"] == 150
        assert result["exit_delay_seconds"] == 300

    def test_cloud_values_are_applied(self, area_manager, hass, caplog):
        """A margin of 50 lx: bright above 70 lx with lights on; delay 120 s."""
        self._with_app(
            area_manager,
            {
                "app_id": "automatic_lighting",
                "bright_margin_lux": 50,
                "exit_delay_seconds": 120,
            },
        )

        result = _read(area_manager, hass, 10)
        assert result["bright_threshold"] == 70
        assert result["exit_delay_seconds"] == 120
        assert _read(area_manager, hass, 70)["is_dark"] is True
        assert _read(area_manager, hass, 71)["is_dark"] is False
        # Lights off: the dark threshold alone decides, whatever the margin
        assert _read(area_manager, hass, 30, light="off")["bright_threshold"] == 20
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        "app",
        [
            pytest.param({"app_id": "automatic_lighting"}, id="cache-from-before"),
            pytest.param(None, id="storage-still-empty"),
        ],
    )
    def test_missing_values_give_today_values(self, area_manager, hass, app, caplog):
        storage = self._with_app(area_manager, app)

        result = _read(area_manager, hass, 10)

        assert result["bright_threshold"] == 150
        assert result["exit_delay_seconds"] == 300
        storage.get_app.assert_not_called()
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_out_of_bounds_values_give_today_values(self, area_manager, hass, caplog):
        """A margin of -10 lx and a delay of 30 s: defaults and a warning each."""
        self._with_app(
            area_manager,
            {
                "app_id": "automatic_lighting",
                "bright_margin_lux": -10,
                "exit_delay_seconds": 30,
            },
        )

        result = _read(area_manager, hass, 10)

        assert result["bright_threshold"] == 150
        assert result["exit_delay_seconds"] == 300
        messages = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any("bright_margin_lux=-10" in m for m in messages)
        assert any("exit_delay_seconds=30" in m for m in messages)

    @pytest.mark.parametrize(
        "outage",
        [
            pytest.param({"return_value": None}, id="cloud-unavailable"),
            pytest.param({"side_effect": TimeoutError("cloud down")}, id="cloud-error"),
        ],
    )
    @pytest.mark.asyncio
    async def test_cached_values_survive_an_outage_and_a_restart(
        self, area_manager, hass, tmp_path, outage
    ):
        """Real AppStorage: values received from the cloud stay applied in an outage.

        Sync 50 lx / 120 s, then a sync that fails, then a restart that reloads
        the cache from disk during the outage: the area keeps 50 lx / 120 s.
        """
        storage_hass = MagicMock()

        async def executor_job(func, *args):
            return func(*args)

        storage_hass.async_add_executor_job = executor_job
        cloud = MagicMock()
        cloud.fetch_activity_types = AsyncMock(return_value={})
        cloud.fetch_app_with_actions = AsyncMock(
            return_value={
                **copy.deepcopy(DEFAULT_AUTOLIGHT_APP),
                "bright_margin_lux": 50,
                "exit_delay_seconds": 120,
            }
        )
        storage = AppStorage(storage_hass, tmp_path)
        assert await storage.async_sync_from_cloud(cloud, "instance-1", ["living_room"])

        cloud.fetch_app_with_actions = AsyncMock(**outage)
        assert not await storage.async_sync_from_cloud(
            cloud, "instance-1", ["living_room"]
        )

        restarted = AppStorage(storage_hass, tmp_path)
        await restarted.async_load()
        area_manager._app_storage = restarted

        result = _read(area_manager, hass, 10)
        assert result["bright_threshold"] == 70
        assert result["exit_delay_seconds"] == 120


def _margin_row(margin, *, instance="instance-1", area="living_room"):
    """An insight row bright_margin_lux as the cloud wrote it until TK-990."""
    return {
        "instance_id": instance,
        "area_id": area,
        "insight_type": "bright_margin_lux",
        "value": {"margin_lux": margin},
        "confidence": 0.25,
    }


async def _jump_store(rules):
    """A LightJumpStore loaded from local storage holding these rules (TK-990)."""
    from ..utils.light_jump import LightJumpStore

    store = LightJumpStore(MagicMock())
    store._local.async_load = AsyncMock(return_value=rules)
    await store.async_load()
    return store


class TestLearnedMarginPerArea:
    """The margin learned for an area replaces the app's in that area only.

    Learned from Linus Brain's own turn-ons (TK-956) and computed locally from
    the jumps kept in Home Assistant (TK-990): learned_margin, set by the setup
    to LightJumpStore.margin. Nothing is read from the cloud for it.
    """

    async def _setup(self, area_manager, rules):
        area_manager._app_storage = None
        store = await _jump_store(rules)
        area_manager.learned_margin = store.margin
        return store

    async def test_learned_margin_applies_to_its_area(self, area_manager, hass, caplog):
        # 5 jumps of 32 lx: 32 * 1.25 = 40 lx
        await self._setup(area_manager, {"living_room": {"jumps": [32.0] * 5}})

        result = _read(area_manager, hass, 10)
        assert result["bright_threshold"] == 60
        assert result["bright_margin_lux"] == 40
        assert result["bright_margin_source"] == "learned"
        assert _read(area_manager, hass, 60)["is_dark"] is True
        assert _read(area_manager, hass, 61)["is_dark"] is False
        kitchen = _read(area_manager, hass, 10, area_id="kitchen")
        assert kitchen["bright_margin_lux"] == 130
        assert kitchen["bright_margin_source"] == "app"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    async def test_lights_off_single_threshold_still(self, area_manager, hass):
        await self._setup(area_manager, {"living_room": {"jumps": [32.0] * 5}})

        result = _read(area_manager, hass, 10, light="off")
        assert result["bright_threshold"] == 20
        assert result["bright_margin_source"] == "learned"

    async def test_a_new_jump_applies_without_reload(self, area_manager, hass):
        store = await self._setup(area_manager, {"living_room": {"jumps": [32.0] * 4}})
        assert _read(area_manager, hass, 10)["bright_margin_source"] == "app"

        store._jumps["living_room"].append(32.0)
        result = _read(area_manager, hass, 10)
        assert result["bright_margin_source"] == "learned"
        assert result["bright_threshold"] == 60

    @pytest.mark.parametrize(
        "rules",
        [
            pytest.param({}, id="nothing-learned"),
            pytest.param({"living_room": {"jumps": [32.0] * 4}}, id="4-jumps"),
            pytest.param({"kitchen": {"jumps": [32.0] * 5}}, id="other-area"),
            pytest.param({"living_room": {"jumps": ["32"] * 5}}, id="invalid-jumps"),
        ],
    )
    async def test_otherwise_the_apps_margin(self, area_manager, hass, rules):
        await self._setup(area_manager, rules)

        result = _read(area_manager, hass, 10)
        assert result["bright_threshold"] == 150
        assert result["bright_margin_source"] == "app"

    def test_not_wired_the_apps_margin(self, area_manager, hass):
        area_manager._app_storage = None
        area_manager.learned_margin = None

        assert area_manager.get_bright_margin("living_room") == (130.0, "app")

    def test_an_insight_from_the_cloud_is_never_read(self, area_manager, hass):
        """A cloud still serving bright_margin_lux changes nothing (TK-990)."""
        from ..utils.insights_manager import InsightsManager

        insights = InsightsManager(MagicMock())
        insights._populate_cache([_margin_row(40)])
        area_manager._app_storage = None
        area_manager._insights_manager = insights
        area_manager.learned_margin = None

        assert area_manager.get_bright_margin("living_room") == (130.0, "app")

    @pytest.mark.parametrize("margin", [-5, 1_000_000, "40", True, float("nan")])
    def test_out_of_bounds_learned_margin(self, area_manager, hass, caplog, margin):
        area_manager._app_storage = None
        area_manager.learned_margin = lambda area_id: margin

        assert area_manager.get_bright_margin("living_room") == (130.0, "app")
        messages = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any("learned bright_margin_lux" in m for m in messages)


class TestActivitySensorDarkStateAttributes:
    """The activity sensor shows the applied limits and the suspension (issue #4)."""

    def test_attributes_show_the_limits_and_the_suspension(self, area_manager, hass):
        """dark_threshold, bright_threshold and bright_off_suspended, read-only."""
        TestDarknessDecisionMatchesPromise._configure(
            area_manager, hass, lux=30, sun=10, threshold=50, use_sun=False, light="on"
        )
        insights = MagicMock()
        insights.get_all_insights_for_area = MagicMock(return_value={})
        coordinator = MagicMock()
        coordinator.instance_id = "instance-1"
        coordinator.data = {}
        coordinator.active_presence_entities = {}
        tracker = MagicMock()
        tracker.get_activity = MagicMock(return_value="occupied")
        tracker.get_time_until_state_loss = MagicMock(return_value=None)
        tracker.get_configured_timeouts = MagicMock(return_value={})
        entry = MagicMock()
        entry.entry_id = "entry-1"

        sensor = LinusAreaContextSensor(
            coordinator,
            area_manager,
            tracker,
            insights,
            None,
            "living_room",
            "Living Room",
            entry,
        )

        attributes = sensor.extra_state_attributes
        assert attributes["dark_threshold"] == 50
        assert attributes["bright_threshold"] == 180
        assert attributes["exit_delay_seconds"] == 300
        assert attributes["bright_margin_lux"] == 130
        assert attributes["bright_margin_source"] == "app"
        assert attributes["bright_off_suspended"] is False

        area_manager.suspend_bright_off("living_room")
        sensor._update_from_activity_tracker()

        assert sensor.extra_state_attributes["bright_off_suspended"] is True
        assert sensor.extra_state_attributes["is_dark"] is True

        # Every light off: the band does not apply, the limits are one value
        TestDarknessDecisionMatchesPromise._configure(
            area_manager, hass, lux=30, sun=10, threshold=50, use_sun=False, light="off"
        )
        sensor._update_from_activity_tracker()

        assert sensor.extra_state_attributes["bright_threshold"] == 50


class TestDarkThresholdSensorShowsTheAppliedValue:
    """sensor.linus_brain_dark_threshold_lux_<area> shows what lighting applies.

    Lighting reads the dark_lux_threshold option, never the cloud insight: the
    sensor showed the insight, a value no decision used (issue #4).
    """

    @staticmethod
    def _sensor(area_manager, insight) -> LinusInsightSensor:
        insights = MagicMock()
        insights.get_insight = MagicMock(return_value=insight)
        coordinator = MagicMock()
        coordinator.instance_id = "instance-1"
        coordinator.area_manager = area_manager
        entry = MagicMock()
        entry.entry_id = "entry-1"
        return LinusInsightSensor(
            coordinator,
            insights,
            "living_room",
            "Living Room",
            "dark_threshold_lux",
            entry,
        )

    def test_the_option_not_the_insight(self, area_manager, hass):
        """Option 50 lx, insight 100 lx: the sensor says 50, like the activity one."""
        TestDarknessDecisionMatchesPromise._configure(
            area_manager, hass, lux=30, sun=10, threshold=50, use_sun=False, light="on"
        )
        insight = {"value": {"threshold": 100}, "source": "global", "confidence": 0.5}

        sensor = self._sensor(area_manager, insight)

        applied = area_manager.get_area_environmental_state("living_room")
        assert sensor.native_value == 50
        assert sensor.native_value == applied["dark_threshold"]
        assert sensor.available
        assert sensor.extra_state_attributes["insight_value"] == 100
        assert sensor.extra_state_attributes["source"] == "global"

    def test_available_without_an_insight(self, area_manager, hass):
        """No cloud insight: the threshold still applies, the sensor shows it."""
        TestDarknessDecisionMatchesPromise._configure(
            area_manager, hass, lux=30, sun=10, threshold=35, use_sun=False
        )

        sensor = self._sensor(area_manager, None)

        assert sensor.native_value == 35
        assert sensor.available
        assert sensor.extra_state_attributes == {"insight_value": None}


class _Room:
    """One area on the real AreaManager: its readings, the sun, and its lights.

    The rule engine's real ActionExecutor resolves the area's lights and calls
    hass.services.async_call, mocked here to switch the lights of the call: the
    next reading sees them on or off, as in a real room. Threshold 20 lx.
    """

    SWITCH_PREFIX = "switch.linus_brain_feature_automatic_lighting_"
    SENSOR = "sensor.living_room_illuminance"

    def __init__(
        self,
        area_manager,
        hass,
        *,
        lux: float | None,
        sun: float = 10.0,
        use_sun: bool = False,
        light: str = "on",
    ) -> None:
        self.area_manager = area_manager
        self.hass = hass
        self.lux = lux
        self.sun = sun
        self.use_sun = use_sun
        self.light = light
        self.switch = "on"
        self.calls: list[str] = []
        hass.services.async_call = AsyncMock(side_effect=self._service)
        self.apply()

    async def _service(self, domain, service, data, blocking=False, **kwargs):
        """A light service switches the area's lights; the others do nothing."""
        self.calls.append(f"{domain}.{service}")
        if domain == "light":
            self.light = "on" if service == "turn_on" else "off"
            self.apply()

    def apply(self) -> None:
        """Publish the readings, the lights and the lighting switch to hass."""
        TestDarknessDecisionMatchesPromise._configure(
            self.area_manager,
            self.hass,
            lux=self.lux,
            sun=self.sun,
            threshold=20,
            use_sun=self.use_sun,
            light=self.light,
        )
        readings = self.hass.states.get.side_effect

        def get_state(entity_id):
            if entity_id.startswith(self.SWITCH_PREFIX):
                return State(entity_id, self.switch)
            return readings(entity_id)

        self.hass.states.get = MagicMock(side_effect=get_state)

    def publish(self, engine, entity_id: str | None = None, **changes) -> None:
        """A state change of an entity, left to the engine's own timers.

        The event carries the old and new states, as hass fires it: a value
        repeated by an attribute-only update is not a new reading.
        """
        entity_id = entity_id or self.SENSOR
        old_state = self.hass.states.get(entity_id)
        for name, value in changes.items():
            setattr(self, name, value)
        self.apply()
        event = MagicMock()
        event.data = {
            "entity_id": entity_id,
            "old_state": old_state,
            "new_state": self.hass.states.get(entity_id),
        }
        engine._async_state_change_handler(event)

    async def reading(self, engine, entity_id: str | None = None, **changes) -> None:
        """A new reading of an entity: evaluate, then run any exit it scheduled."""
        self.publish(engine, entity_id, **changes)
        for tasks in (engine._debounce_tasks, engine._exit_timeout_tasks):
            pending = [task for task in tasks.values() if not task.done()]
            if pending:
                # Bounded: an exit that re-arms with a 0 s delay never ends
                await asyncio.wait_for(asyncio.gather(*pending), timeout=5)


@pytest.fixture
def make_engine(area_manager, hass, monkeypatch):
    """Build a rule engine on the real AreaManager, for one area.

    Default automatic lighting app, real condition evaluator and ActionExecutor;
    someone is moving in the area. The debounce is 0.
    """
    monkeypatch.setattr(rule_engine_module, "DEBOUNCE_SECONDS", 0)
    hass.data = {}
    engines: list[RuleEngine] = []

    def build(area_id: str) -> RuleEngine:
        tracker = MagicMock()
        tracker.async_initialize = AsyncMock()
        tracker.async_evaluate_activity = AsyncMock(return_value="movement")
        tracker.get_activity = MagicMock(return_value="movement")
        # No entry date: the once-per-entry guard of #43 stays out of these
        # tests (test_manual_light_off.py covers it), unless a test sets one
        tracker.get_activity_start = MagicMock(return_value=None)
        tracker._activities = {}
        storage = MagicMock()
        storage.get_assignments = MagicMock(
            return_value={
                area_id: {
                    "area_id": area_id,
                    "app_id": "automatic_lighting",
                    "enabled": True,
                }
            }
        )
        storage.get_app = MagicMock(return_value=_default_app_with_patched_delay())
        storage._data = {}
        engines.append(RuleEngine(hass, "entry-1", tracker, storage, area_manager))
        return engines[-1]

    yield build

    for engine in engines:
        for task in [
            *engine._debounce_tasks.values(),
            *engine._exit_timeout_tasks.values(),
        ]:
            task.cancel()


class TestBrightnessFlapping:
    """Issue #4 on a real AreaManager: no off/on loop while the area is occupied.

    The rule engine runs the default automatic lighting app with the real
    condition evaluator and the real ActionExecutor; only hass's service calls
    are mocked (see _Room). The exit delay is 0 (``no_exit_delay`` fixture) and
    so is the debounce.
    """

    async def test_issue_timeline_never_turns_the_lights_off(
        self, make_engine, area_manager, hass
    ):
        """The example of issue #4: the lamps bring the sensor to 60-64 lx.

        Below the bright limit (150 lx) the area stays dark: no turn-off at all,
        where the single 20 lx threshold turned the lights off and on every 40 s.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        for lux in (64, 1, 60, 1, 62):
            await room.reading(engine, lux=lux)

        assert room.calls == []
        assert area_manager.get_area_environmental_state("living_room")["is_dark"]

    async def test_unchanged_value_is_not_the_first_reading(
        self, make_engine, area_manager, hass, freezer
    ):
        """An event that repeats the last lux leaves the turn-off waiting.

        An attribute-only update (Zigbee2MQTT attributes, a sensor that sends
        its stale lux with each motion message) fires a state change whose
        value did not change. It cleared the marker, so the real 1 lx that
        followed did not suspend, and the lamps turned off again.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()  # dark, lights on, someone moving

        await room.reading(engine, lux=200)  # lamps above 150: exit (0 s), off
        assert room.calls == ["light.turn_off"]
        freezer.tick(timedelta(minutes=3))  # a bright reading would count now

        await room.reading(engine, lux=200)  # same value: an attribute changed
        assert "living_room" in engine._bright_off_pending

        await room.reading(engine, lux=1)  # the real first reading: dark
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")

        await room.reading(engine, lux=200)  # the lamps again: they stay on
        assert room.calls == ["light.turn_off", "light.turn_on"]

    async def test_lamps_fading_out_do_not_defeat_the_self_correction(
        self, make_engine, area_manager, hass, freezer
    ):
        """200 lx, off, then 167 and 90 lx while the lamps go out, then 1 lx.

        Lamps that fade out, a group whose bulbs report one by one, a sensor that
        reports late: the reading goes down in steps after the call. The first
        bright step cleared the marker, so the settled 1 lx turned the lights on
        without a suspension and the next lamps reading turned them off again,
        every exit delay. Decision of 2026-11-09: within 2 minutes of the end of
        the call a bright reading does not judge the turn-off; a dark one does.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()  # dark, lights on, someone moving

        await room.reading(engine, lux=200)  # the lamps above 150 lx: off
        assert room.calls == ["light.turn_off"]

        for lux in (167, 90):  # the lamps going out, lights already off
            freezer.tick(timedelta(seconds=20))
            await room.reading(engine, lux=lux)
            assert "living_room" in engine._bright_off_pending
        assert room.calls == ["light.turn_off"]

        freezer.tick(timedelta(seconds=20))
        await room.reading(engine, lux=1)  # settled: the light was the lamps'
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")
        assert engine._bright_off_pending == {}

        for _ in range(3):  # the lamps again, one exit delay after another
            freezer.tick(timedelta(minutes=6))
            await room.reading(engine, lux=200)
            await room.reading(engine, lux=90)
        assert room.calls == ["light.turn_off", "light.turn_on"]

    async def test_bright_reading_after_the_settle_time_clears_the_marker(
        self, make_engine, area_manager, hass, freezer
    ):
        """Still bright 2 minutes after the call: the turn-off was right.

        A dark reading later in the visit is dusk, not the lamps: an ordinary
        turn-on, without a suspension.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()  # dark, lights on, someone moving

        await room.reading(engine, lux=200)
        assert room.calls == ["light.turn_off"]
        freezer.tick(timedelta(seconds=BRIGHT_OFF_SETTLE_SECONDS + 1))

        await room.reading(engine, lux=90)  # daylight, lights off
        assert engine._bright_off_pending == {}

        freezer.tick(timedelta(hours=2))
        await room.reading(engine, lux=5)  # dusk
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert not area_manager.is_bright_off_suspended("living_room")

    async def test_skipped_self_correction_is_used_up(
        self, make_engine, area_manager, hass
    ):
        """The self-correction's evaluation skipped (switch off): no later bypass.

        The flag that lets one turn-on ignore the enter cooldown outlived an
        evaluation skipped before the turn-on, here because the switch was off.
        A later dark transition (30 lx for a moment, then 1 lx again) then
        turned the lights on despite the cooldown.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=40, light="off")
        await engine.async_initialize()  # bright, lights off, someone moving

        await room.reading(engine, lux=5)  # dusk: on, the enter cooldown starts
        await room.reading(engine, lux=200)  # the lamps above 150 lx: off
        assert room.calls == ["light.turn_on", "light.turn_off"]

        room.switch = "off"
        await room.reading(engine, lux=1)  # the lamps' light: suspended, but skipped
        assert area_manager.is_bright_off_suspended("living_room")
        assert engine._self_correction_due == set()
        assert room.calls == ["light.turn_on", "light.turn_off"]

        room.switch = "on"
        blocks = engine._stats["cooldown_blocks"]
        await room.reading(engine, lux=30)  # lights off: bright for a moment
        await room.reading(engine, lux=1)  # dark transition, within the cooldown
        assert engine._stats["cooldown_blocks"] == blocks + 1
        assert room.calls == ["light.turn_on", "light.turn_off"]

    async def test_self_correction_without_transition_is_not_kept(
        self, make_engine, area_manager, hass
    ):
        """Dark through the sun first: the suspending reading has no evaluation.

        The sun turned the lights back on before the dark lux reading came, so
        that reading suspends the area without a transition, and no evaluation
        uses the self-correction: it must not wait for a later dark transition.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1, sun=10, use_sun=True)
        await engine.async_initialize()  # dark, lights on, someone moving

        await room.reading(engine, lux=200)  # the lamps above 150 lx: off
        await room.reading(engine, "sun.sun", sun=-5)  # dusk through the sun: on
        assert room.calls == ["light.turn_off", "light.turn_on"]

        await room.reading(engine, lux=1)  # already dark: no transition
        assert area_manager.is_bright_off_suspended("living_room")
        assert engine._self_correction_due == set()

    async def test_lamps_above_the_bright_limit_turn_off_once(
        self, make_engine, area_manager, hass
    ):
        """The lamps push the sensor above 150 lx: one off/on, then stable.

        Brightness turns the lights off; the first reading after that is dark, so
        they come back on and brightness no longer turns them off, whatever the
        lamps add, until the area is empty.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()  # dark, lights on, someone moving

        await room.reading(engine, lux=200)
        assert room.calls == ["light.turn_off"]
        assert room.light == "off"

        await room.reading(engine, lux=1)
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")

        # The lamps are back on: inside the band, then above the bright limit
        for lux in (100, 400, 60, 900):
            await room.reading(engine, lux=lux)

        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert engine._exit_timeout_tasks == {}

        # The area empties: the suspension ends, brightness decides again
        engine.activity_tracker.get_activity.return_value = "empty"
        engine.activity_tracker.async_evaluate_activity.return_value = "empty"
        await engine._async_evaluate_and_execute("living_room")

        assert not area_manager.is_bright_off_suspended("living_room")
        assert not area_manager.get_area_environmental_state("living_room")["is_dark"]

    async def test_sunrise_does_not_turn_off_an_area_without_sensor(
        self, make_engine, area_manager, hass
    ):
        """No illuminance sensor: the sun turns the lights on, never off.

        With closed shutters the sun says nothing about the room; only an empty
        area turns its lights off.
        """
        engine = make_engine("bedroom")
        room = _Room(area_manager, hass, lux=None, sun=-10, use_sun=True)
        await engine.async_initialize()
        assert engine._previous_env_state["bedroom"] == {"is_dark": True}

        await room.reading(engine, "sun.sun", sun=10)

        assert engine._previous_env_state["bedroom"] == {"is_dark": False}
        assert room.calls == []
        assert engine._exit_timeout_tasks == {}

    async def test_lights_already_off_are_not_turned_off_for_brightness(
        self, make_engine, area_manager, hass
    ):
        """Lights off by hand in a dark area, then bright: no turn-off, no marker.

        A turn-off of lights already off was still marked, so the next dark
        reading suspended the area: brightness then never turned the lights off
        again during the visit, even in full daylight.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=10, light="off")
        await engine.async_initialize()  # dark, lights off by hand, someone moving

        await room.reading(engine, lux=30)  # 30 lx with every light off: bright
        assert room.calls == []
        assert engine._bright_off_pending == {}

        await room.reading(engine, lux=15)  # dark: an ordinary turn-on
        assert room.calls == ["light.turn_on"]
        assert not area_manager.is_bright_off_suspended("living_room")

        await room.reading(engine, lux=600)  # full daylight: brightness turns off
        assert room.calls == ["light.turn_on", "light.turn_off"]
        assert not area_manager.get_area_environmental_state("living_room")["is_dark"]


class TestExitChecksAgainAtExpiry:
    """The brightness exit looks at the area again before turning off (issue #4).

    Acceptance criterion: in an occupied room, lights turn off once the reading
    stays above the bright value for the delay. These run the real exit timer and
    debounce, shortened, on the real AreaManager.
    """

    @pytest.fixture(autouse=True)
    def short_timers(self, monkeypatch):
        """A 0.5 s exit delay; each test sets its own debounce."""
        monkeypatch.setattr(rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", 0.5)

    async def test_dark_just_before_expiry_gives_no_turn_off(
        self, make_engine, area_manager, hass, monkeypatch
    ):
        """A dark reading whose evaluation comes after the expiry still counts.

        Debounce 0.5 s: bright at 0 s, exit scheduled at 0.5 s, due at 1.0 s; dark
        at 0.8 s, evaluated only at 1.3 s. The exit sees the dark area itself.
        """
        monkeypatch.setattr(rule_engine_module, "DEBOUNCE_SECONDS", 0.5)
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)
        await asyncio.sleep(0.8)
        assert "living_room" in engine._exit_timeout_tasks
        room.publish(engine, lux=1)
        await asyncio.sleep(0.35)  # past the expiry, before the evaluation

        assert room.calls == []
        assert engine._exit_timeout_tasks == {}

        await asyncio.sleep(0.4)  # the dark evaluation: lights already on
        assert "light.turn_off" not in room.calls

    async def test_spike_back_inside_the_band_rearms(
        self, make_engine, area_manager, hass
    ):
        """Above 150 lx, then back to 60-100 lx: no turn-off, one more delay.

        The area stays bright inside the band, so no new became_bright would
        schedule another exit: the pending one waits again rather than being lost.
        Once the reading is above the bright limit at expiry, the lights go off.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)
        await asyncio.sleep(0.1)
        first_start = engine._exit_timeout_metadata["living_room"]["start_time"]
        room.publish(engine, lux=80)
        await asyncio.sleep(0.6)  # the first expiry, at 80 lx

        assert room.calls == []
        assert not engine._exit_timeout_tasks["living_room"].done()
        assert engine._exit_timeout_metadata["living_room"]["start_time"] > first_start

        room.publish(engine, lux=60)
        await asyncio.sleep(0.5)  # the second expiry, at 60 lx
        assert room.calls == []

        room.publish(engine, lux=170)
        await asyncio.sleep(0.6)  # the third expiry, at 170 lx

        assert room.calls == ["light.turn_off"]
        assert engine._exit_timeout_tasks == {}

    async def test_still_above_the_bright_limit_at_expiry_turns_off(
        self, make_engine, area_manager, hass
    ):
        """The reading stays above 150 lx for the delay: the lights go off."""
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)
        await asyncio.sleep(0.3)
        assert room.calls == []
        await asyncio.sleep(0.4)

        assert room.calls == ["light.turn_off"]

    async def test_rearming_ends_when_the_area_empties(
        self, make_engine, area_manager, hass
    ):
        """An exit waiting inside the band stops once the area is empty."""
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)
        await asyncio.sleep(0.1)
        room.publish(engine, lux=80)
        await asyncio.sleep(0.6)
        assert not engine._exit_timeout_tasks["living_room"].done()

        engine.activity_tracker.get_activity.return_value = "empty"
        await asyncio.sleep(0.6)

        assert room.calls == []
        assert engine._exit_timeout_tasks == {}

    @pytest.mark.parametrize(
        ("activity", "calls"),
        [
            pytest.param("occupied", ["light.turn_off"], id="occupied-has-exit"),
            pytest.param("inactive", ["light.turn_off"], id="inactive-has-exit"),
        ],
    )
    async def test_activity_at_expiry_needs_an_exit(
        self, make_engine, area_manager, hass, activity, calls
    ):
        """Scheduled in movement, due in another activity: that one decides.

        The default app has an exit in occupied (issue #46, decided on
        2026-12-22) and in inactive, so the lights go off. An area turns
        occupied after 300 s of presence, the length of the exit delay itself:
        without that exit, the turn-off was dropped and the lights stayed on in
        daylight until the area emptied.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)  # during movement: exit scheduled
        await asyncio.sleep(0.1)
        assert "living_room" in engine._exit_timeout_tasks
        engine.activity_tracker.get_activity.return_value = activity
        await asyncio.sleep(0.6)

        assert room.calls == calls
        assert engine._exit_timeout_tasks == {}

    async def test_no_reading_at_expiry_waits_for_one(
        self, make_engine, area_manager, hass
    ):
        """The sensor unavailable at expiry: the sun alone does not turn off.

        Same rule as an area without a sensor. The exit waits one more delay,
        and turns off once a reading above the bright limit is back.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1, use_sun=True, sun=-5)
        await engine.async_initialize()
        await room.reading(engine, "sun.sun", sun=10)  # day; still dark at 1 lx

        room.publish(engine, lux=200)  # bright: exit scheduled
        await asyncio.sleep(0.1)
        room.lux = None  # the sensor becomes unavailable
        room.apply()
        await asyncio.sleep(0.6)  # past the expiry

        assert room.calls == []
        assert not engine._exit_timeout_tasks["living_room"].done()

        room.publish(engine, lux=200)  # back, above the bright limit
        await asyncio.sleep(0.5)  # the next expiry

        assert room.calls == ["light.turn_off"]

    async def test_activity_without_exit_at_expiry_drops_the_turn_off(
        self, make_engine, area_manager, hass
    ):
        """A custom app with nothing for occupied: the turn-off is still dropped.

        The guard of _exit_verdict stays for such an app (the default app before
        issue #46): a turn-off there would leave the room dark, since no turn-on
        for darkness exists in that activity to correct it.
        """
        engine = make_engine("living_room")
        app = _default_app_with_patched_delay()
        del app["activity_actions"]["occupied"]
        engine.app_storage.get_app.return_value = app
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)
        await asyncio.sleep(0.1)
        engine.activity_tracker.get_activity.return_value = "occupied"
        await asyncio.sleep(0.6)
        await room.reading(engine, lux=1)

        assert room.calls == []
        assert room.light == "on"
        assert engine._bright_off_pending == {}
        assert not area_manager.is_bright_off_suspended("living_room")
        assert engine._self_correction_due == set()

    async def test_turn_off_due_in_occupied_then_dark_turns_back_on(
        self, make_engine, area_manager, hass
    ):
        """Movement, bright, occupied at expiry: off; then dark: back on, once.

        The lamps were lighting the sensor: the self-correction turns the lights
        back on in occupied too, and brightness no longer turns them off until
        the area is empty, whatever the lamps add.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        room.publish(engine, lux=200)  # during movement: exit scheduled
        await asyncio.sleep(0.1)
        engine.activity_tracker.get_activity.return_value = "occupied"
        await asyncio.sleep(0.6)  # due in occupied
        assert room.calls == ["light.turn_off"]

        await room.reading(engine, lux=1)
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")

        for lux in (100, 400, 900):
            room.publish(engine, lux=lux)
            await asyncio.sleep(0.6)
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert engine._exit_timeout_tasks == {}


class TestOccupiedBrightness:
    """Issue #46: brightness turns the lights off in occupied too.

    An area turns occupied after 5 minutes of presence (mmWave, media). The
    default app has the same entry for occupied as for movement, like the cloud
    app (migration 2025-11-16_step2_add_occupied_and_update_activities.sql).
    Real AreaManager, condition evaluator and ActionExecutor; exit delay and
    debounce 0, as in TestBrightnessFlapping. The scenarios are those of #47.
    """

    def test_default_app_occupied_is_movement(self):
        """Same conditions, turn-on, exit and logic as movement."""
        actions = DEFAULT_AUTOLIGHT_APP["activity_actions"]
        movement, occupied = actions["movement"], actions["occupied"]

        def strip(items):
            return [
                {k: v for k, v in item.items() if k != "description"} for item in items
            ]

        assert occupied["activity_id"] == "occupied"
        for key in ("conditions", "actions", "on_exit"):
            assert strip(occupied[key]) == strip(movement[key]), key
        assert occupied["logic"] == movement["logic"]

    @pytest.fixture
    def occupied_engine(self, make_engine):
        """An engine whose area has someone in it for more than 5 minutes."""

        def build(area_id: str) -> RuleEngine:
            engine = make_engine(area_id)
            engine.activity_tracker.get_activity.return_value = "occupied"
            engine.activity_tracker.async_evaluate_activity.return_value = "occupied"
            return engine

        return build

    async def test_bright_occupied_room_turns_off(
        self, occupied_engine, area_manager, hass
    ):
        """Dark, lights on, occupied; daylight above 150 lx: the lights go off.

        Before #46 an occupied area that became bright scheduled no turn-off
        ("No actions defined"): the lights stayed on until the area emptied.
        """
        engine = occupied_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        await room.reading(engine, lux=600)

        assert room.calls == ["light.turn_off"]
        assert room.light == "off"

    async def test_dark_again_turns_back_on_without_flapping(
        self, occupied_engine, area_manager, hass
    ):
        """Off for brightness, then dark: back on, then stable until empty.

        The lamps push the sensor above 150 lx: one off/on, then brightness no
        longer turns them off, whatever the lamps add, until the area is empty.
        """
        engine = occupied_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        await room.reading(engine, lux=200)
        assert room.calls == ["light.turn_off"]

        await room.reading(engine, lux=1)
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")

        for lux in (100, 400, 60, 900):
            await room.reading(engine, lux=lux)
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert engine._exit_timeout_tasks == {}

        engine.activity_tracker.get_activity.return_value = "empty"
        engine.activity_tracker.async_evaluate_activity.return_value = "empty"
        await engine._async_evaluate_and_execute("living_room")
        assert not area_manager.is_bright_off_suspended("living_room")

    async def test_lamps_inside_the_band_never_turn_off(
        self, occupied_engine, area_manager, hass
    ):
        """The timeline of #47 in occupied: 64/1/60/1/62 lx, no turn-off at all."""
        engine = occupied_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        for lux in (64, 1, 60, 1, 62):
            await room.reading(engine, lux=lux)

        assert room.calls == []
        assert room.light == "on"

    async def test_entering_occupied_in_the_dark_turns_on(
        self, make_engine, area_manager, hass, freezer
    ):
        """The turn-on side of the entry: like movement, it runs once per entry.

        Lights turned off during movement (not through the event bus here, so
        no suspension of #49), then the area turns occupied in the dark: the
        lights go back on at 100 %, once. A presence event past the 30 s
        cooldown no longer replays it (#43, TK-943).
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()  # dark, lights on, someone moving
        room.light = "off"  # turned off by hand
        room.apply()

        tracker = engine.activity_tracker
        tracker.get_activity.return_value = "occupied"
        tracker.async_evaluate_activity.return_value = "occupied"
        tracker.get_activity_start.return_value = datetime.now().astimezone()
        await engine._async_evaluate_and_execute("living_room")
        assert room.calls == ["light.turn_on"]

        room.light = "off"
        room.apply()
        freezer.tick(timedelta(seconds=10))
        await engine._async_evaluate_and_execute("living_room")  # in cooldown
        assert room.calls == ["light.turn_on"]

        freezer.tick(timedelta(seconds=25))
        await engine._async_evaluate_and_execute("living_room")  # same entry
        assert room.calls == ["light.turn_on"]

    async def test_daylight_stays_off_then_dusk_turns_on(
        self, occupied_engine, area_manager, hass, freezer
    ):
        """Right turn-off: still bright 2 minutes later, dusk turns on, no suspension."""
        engine = occupied_engine("living_room")
        room = _Room(area_manager, hass, lux=1)
        await engine.async_initialize()

        await room.reading(engine, lux=600)
        freezer.tick(timedelta(seconds=BRIGHT_OFF_SETTLE_SECONDS + 1))
        await room.reading(engine, lux=90)  # daylight, lights off
        assert engine._bright_off_pending == {}

        freezer.tick(timedelta(hours=2))
        await room.reading(engine, lux=5)  # dusk
        assert room.calls == ["light.turn_off", "light.turn_on"]
        assert not area_manager.is_bright_off_suspended("living_room")


class TestDefaultConfigEndToEnd:
    """A day of issue #4 with the default options: the sun and a sensor, 20 lx.

    Real AreaManager and RuleEngine, real exit timer and debounce, shortened;
    only hass's service calls are mocked (see _Room).
    """

    DELAY = 0.3

    @pytest.fixture(autouse=True)
    def short_timers(self, monkeypatch):
        """A 0.3 s exit delay instead of 5 minutes."""
        monkeypatch.setattr(
            rule_engine_module, "ENVIRONMENTAL_EXIT_DELAY_SECONDS", self.DELAY
        )

    async def test_dusk_to_morning_then_self_correction(
        self, make_engine, area_manager, hass
    ):
        """Dusk, lamps at 64 lx, sunrise, exit, 1 lx, back on and suspended.

        At sunrise the lamps alone hold 64 lx, inside the band: the exit waits
        one more delay at each expiry, and leaves the lights on as long as the
        reading stays there. It runs once daylight takes the reading above
        150 lx. The room is then at 1 lx (the light was the lamps'): the first
        reading after the turn-off is dark, so the lights come back on despite
        the enter cooldown of the dusk turn-on, and stay on.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=40, sun=10, use_sun=True, light="off")
        await engine.async_initialize()  # daytime, lights off, someone moving

        await room.reading(engine, "sun.sun", sun=2, lux=25)  # dusk, through the sun
        assert room.calls == ["light.turn_on"]

        await room.reading(engine, lux=64)  # the lamps
        assert room.calls == ["light.turn_on"]

        room.publish(engine, "sun.sun", sun=10)  # sunrise
        await asyncio.sleep(self.DELAY * 1.5)  # the first expiry, at 64 lx
        assert room.calls == ["light.turn_on"]
        assert not engine._exit_timeout_tasks["living_room"].done()

        room.publish(engine, lux=170)  # daylight and the lamps
        await asyncio.sleep(self.DELAY)  # the next expiry
        assert room.calls == ["light.turn_on", "light.turn_off"]
        assert engine._exit_timeout_tasks == {}

        assert not engine._check_environmental_cooldown("living_room", "enter")
        await room.reading(engine, lux=1)
        assert room.calls == ["light.turn_on", "light.turn_off", "light.turn_on"]
        assert area_manager.is_bright_off_suspended("living_room")

        for lux in (64, 170, 64):  # the lamps, with or without daylight
            await room.reading(engine, lux=lux)

        assert room.calls == ["light.turn_on", "light.turn_off", "light.turn_on"]
        assert engine._exit_timeout_tasks == {}

    async def test_room_bright_without_lamps_stays_off(
        self, make_engine, area_manager, hass
    ):
        """A room at 20-150 lx in daylight: off after the exit, and no loop.

        With every light off the dark threshold alone decides: 25 lx is not
        dark, so nothing turns the lights back on. These readings come within
        2 minutes of the call: they do not judge the turn-off, which keeps
        waiting for a reading that does.
        """
        engine = make_engine("living_room")
        room = _Room(area_manager, hass, lux=1, sun=-5, use_sun=True, light="on")
        await engine.async_initialize()  # night, lights on, someone moving

        await room.reading(engine, "sun.sun", sun=10, lux=200)  # morning
        assert room.calls == ["light.turn_off"]

        for lux in (120, 60, 25, 140, 30, 90):
            await room.reading(engine, lux=lux)

        assert room.calls == ["light.turn_off"]
        assert not area_manager.get_area_environmental_state("living_room")["is_dark"]
        assert not area_manager.is_bright_off_suspended("living_room")
        assert "living_room" in engine._bright_off_pending
        assert engine._exit_timeout_tasks == {}


class TestAreaManagerAreaQueries:
    """Test area eligibility and query methods."""

    def test_get_activity_tracking_areas_returns_areas_with_presence(
        self, area_manager
    ):
        """Test getting areas with activity tracking capability."""
        result = area_manager.get_activity_tracking_areas()

        assert "living_room" in result
        assert result["living_room"] == "Living Room"
        assert "bedroom" in result
        assert result["bedroom"] == "Bedroom"
        assert "kitchen" not in result

    def test_get_light_automation_eligible_areas_requires_lights_and_presence(
        self, area_manager
    ):
        """Test that light automation requires both lights and presence detection."""
        result = area_manager.get_light_automation_eligible_areas()

        assert "living_room" in result
        assert "bedroom" in result
        assert "kitchen" not in result

    def test_get_all_areas_returns_all_monitored_areas(self, area_manager):
        """Test getting all areas with monitored entities."""
        result = area_manager.get_all_areas()

        assert "living_room" in result
        assert result["living_room"] == "Living Room"
        assert "bedroom" in result
        assert result["bedroom"] == "Bedroom"

    @pytest.mark.asyncio
    async def test_get_all_area_states_returns_list_of_area_data(
        self, area_manager, hass
    ):
        """Test getting state data for all areas."""

        def get_state(entity_id):
            states = {
                "binary_sensor.living_room_motion": State(
                    "binary_sensor.living_room_motion", "on"
                ),
                "binary_sensor.living_room_presence": State(
                    "binary_sensor.living_room_presence", "off"
                ),
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "50",
                    attributes={"device_class": "illuminance"},
                ),
                "media_player.living_room_tv": State(
                    "media_player.living_room_tv", "playing"
                ),
                "binary_sensor.bedroom_motion": State(
                    "binary_sensor.bedroom_motion", "off"
                ),
                "sensor.bedroom_temperature": State(
                    "sensor.bedroom_temperature",
                    "22",
                    attributes={"device_class": "temperature"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = await area_manager.get_all_area_states()

        assert len(result) >= 2
        area_ids = [area["area_id"] for area in result]
        assert "living_room" in area_ids
        assert "bedroom" in area_ids


class TestAreaManagerEntityQueries:
    """Test entity query methods."""

    def test_get_entity_area_returns_area_id(self, area_manager):
        """Test getting area ID for specific entity."""
        result = area_manager.get_entity_area("binary_sensor.living_room_motion")
        assert result == "living_room"

    def test_get_entity_area_returns_none_for_unknown_entity(self, area_manager):
        """Test that unknown entity returns None."""
        result = area_manager.get_entity_area("sensor.unknown")
        assert result is None

    def test_get_area_entities_returns_all_entities_in_area(self, area_manager):
        """Test getting all entities in an area."""
        result = area_manager.get_area_entities("living_room")

        assert "binary_sensor.living_room_motion" in result
        assert "binary_sensor.living_room_presence" in result
        assert "sensor.living_room_illuminance" in result
        assert "light.living_room" in result
        assert "media_player.living_room_tv" in result

    def test_get_area_entities_filters_by_domain(self, area_manager):
        """Test filtering entities by domain."""
        result = area_manager.get_area_entities("living_room", domain="binary_sensor")

        assert "binary_sensor.living_room_motion" in result
        assert "binary_sensor.living_room_presence" in result
        assert "sensor.living_room_illuminance" not in result
        assert "light.living_room" not in result

    def test_get_area_entities_filters_by_device_class(self, area_manager):
        """Test filtering entities by device class."""
        result = area_manager.get_area_entities(
            "living_room", domain="binary_sensor", device_class="motion"
        )

        assert "binary_sensor.living_room_motion" in result
        assert "binary_sensor.living_room_presence" not in result

    def test_get_tracking_entities_returns_monitored_entities(self, area_manager):
        """Test getting entities used for activity tracking."""
        result = area_manager.get_tracking_entities("living_room")

        assert "binary_sensor.living_room_motion" in result
        assert "binary_sensor.living_room_presence" in result
        assert "sensor.living_room_illuminance" in result
        assert "media_player.living_room_tv" in result
        assert "light.living_room" not in result


class TestAreaManagerBinaryPresence:
    """Test binary presence detection."""

    def test_compute_presence_detected_motion_on(self, area_manager):
        """Test presence detected with motion sensor on."""
        entity_states = {"motion": "on"}
        detected = area_manager._compute_presence_detected(entity_states)
        assert detected is True

    def test_compute_presence_detected_all_off(self, area_manager):
        """Test no presence when all sensors off."""
        entity_states = {"motion": "off", "presence": "off", "occupancy": "off"}
        detected = area_manager._compute_presence_detected(entity_states)
        assert detected is False

    def test_compute_presence_detected_any_sensor_triggers(self, area_manager):
        """Test that any active sensor triggers presence."""
        assert area_manager._compute_presence_detected({"presence": "on"}) is True
        assert area_manager._compute_presence_detected({"occupancy": "on"}) is True
        assert area_manager._compute_presence_detected({"media": "playing"}) is True
        assert area_manager._compute_presence_detected({"media": "on"}) is True

    def test_compute_presence_detected_media_off_state(self, area_manager):
        """Test media player off state doesn't trigger presence."""
        entity_states = {"media": "off"}
        detected = area_manager._compute_presence_detected(entity_states)
        assert detected is False

    @pytest.mark.asyncio
    async def test_get_area_state_returns_presence_detected(self, area_manager, hass):
        """Test that area state includes presence_detected boolean."""

        def get_state(entity_id):
            states = {
                "binary_sensor.living_room_motion": State(
                    "binary_sensor.living_room_motion",
                    "on",
                    attributes={"device_class": "motion"},
                ),
                "binary_sensor.living_room_presence": State(
                    "binary_sensor.living_room_presence",
                    "on",
                    attributes={"device_class": "presence"},
                ),
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "50",
                    attributes={"device_class": "illuminance"},
                ),
                "media_player.living_room_tv": State(
                    "media_player.living_room_tv", "playing"
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = await area_manager.get_area_state("living_room")

        assert result is not None
        assert "presence_detected" in result
        assert result["presence_detected"] is True
        assert "active_presence_entities" in result
        assert "binary_sensor.living_room_motion" in result["active_presence_entities"]
        assert "media_player.living_room_tv" in result["active_presence_entities"]


class TestAreaManagerEdgeCases:
    """Test edge cases and error handling."""

    def test_is_dark_with_exact_threshold_illuminance(self, area_manager, hass):
        """Test is_dark when illuminance exactly equals threshold (20)."""

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "20.0",  # Exactly at threshold
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 45}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state("living_room")

        # At threshold should be NOT dark (< is strictly less than)
        assert result["is_dark"] is False
        assert result["illuminance"] == 20.0

    def test_is_dark_with_exact_sun_elevation_threshold(self, area_manager, hass):
        """Test is_dark when sun elevation exactly equals threshold (3)."""

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "100",
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 3.0}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state("living_room")

        # At threshold should be NOT dark (< is strictly less than)
        assert result["is_dark"] is False
        assert result["sun_elevation"] == 3.0

    def test_is_dark_just_below_illuminance_threshold(self, area_manager, hass):
        """Test is_dark when illuminance is just below threshold."""

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "19.9",  # Just below threshold
                    attributes={"device_class": "illuminance"},
                ),
                "sun.sun": State(
                    "sun.sun", "above_horizon", attributes={"elevation": 45}
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_environmental_state("living_room")

        assert result["is_dark"] is True
        assert result["illuminance"] == 19.9

    def test_illuminance_with_invalid_numeric_value(self, area_manager, hass):
        """Test illuminance handles invalid numeric values gracefully."""

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "unavailable",  # Invalid value
                    attributes={"device_class": "illuminance"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_illuminance("living_room")

        # Should return None when value is invalid
        assert result is None

    def test_temperature_with_non_numeric_state(self, area_manager, hass):
        """Test temperature sensor with non-numeric state."""

        def get_state(entity_id):
            states = {
                "sensor.bedroom_temperature": State(
                    "sensor.bedroom_temperature",
                    "unknown",
                    attributes={"device_class": "temperature"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_temperature("bedroom")

        # Should return None when all sensors are invalid
        assert result is None

    def test_humidity_with_unavailable_state(self, area_manager, hass):
        """Test humidity sensor with unavailable state."""

        def get_state(entity_id):
            states = {
                "sensor.bedroom_humidity": State(
                    "sensor.bedroom_humidity",
                    "unavailable",
                    attributes={"device_class": "humidity"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_humidity("bedroom")

        # Should return None when sensor unavailable
        assert result is None

    @pytest.mark.asyncio
    async def test_get_area_state_with_nonexistent_area(self, area_manager):
        """Test getting state for area that doesn't exist."""
        result = await area_manager.get_area_state("nonexistent_area")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_area_state_with_no_entities(self, area_manager, hass):
        """Test area with no monitored entities."""
        # Kitchen has no presence sensors in fixture
        result = await area_manager.get_area_state("empty_area")

        # Should return None for areas with no entities
        assert result is None

    def test_get_entity_area_with_none_entity(self, area_manager):
        """Test get_entity_area with None entity result."""
        result = area_manager.get_entity_area("sensor.does_not_exist")

        assert result is None

    def test_illuminance_averaging_with_one_invalid_sensor(
        self, mock_registry_entry_factory, area_manager, entity_registry_mock, hass
    ):
        """Test illuminance averaging when one sensor has invalid value."""
        entities = entity_registry_mock.entities.copy()
        entities["sensor.living_room_illuminance_2"] = mock_registry_entry_factory(
            "sensor.living_room_illuminance_2",
            area_id="living_room",
            original_device_class="illuminance",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "50",
                    attributes={"device_class": "illuminance"},
                ),
                "sensor.living_room_illuminance_2": State(
                    "sensor.living_room_illuminance_2",
                    "unavailable",  # Invalid
                    attributes={"device_class": "illuminance"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_illuminance("living_room")

        # Should average only valid sensors
        assert result == 50.0

    def test_illuminance_averaging_with_multiple_valid_sensors(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test illuminance averaging with 3+ valid sensors."""
        # Add more illuminance sensors to living room
        entities = entity_registry_mock.entities.copy()
        entities["sensor.living_room_illuminance_2"] = mock_registry_entry_factory(
            "sensor.living_room_illuminance_2",
            area_id="living_room",
            original_device_class="illuminance",
        )
        entities["sensor.living_room_illuminance_3"] = mock_registry_entry_factory(
            "sensor.living_room_illuminance_3",
            area_id="living_room",
            original_device_class="illuminance",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "sensor.living_room_illuminance": State(
                    "sensor.living_room_illuminance",
                    "10.0",
                    attributes={"device_class": "illuminance"},
                ),
                "sensor.living_room_illuminance_2": State(
                    "sensor.living_room_illuminance_2",
                    "20.0",
                    attributes={"device_class": "illuminance"},
                ),
                "sensor.living_room_illuminance_3": State(
                    "sensor.living_room_illuminance_3",
                    "30.0",
                    attributes={"device_class": "illuminance"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        # Create new AreaManager instance after modifying entities
        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )
        area_manager = AreaManager(hass)

        result = area_manager.get_area_illuminance("living_room")

        # Should average all 3 sensors: (10 + 20 + 30) / 3 = 20.0
        assert result == 20.0

    def test_humidity_averaging_ignores_invalid_values(
        self, mock_registry_entry_factory, area_manager, entity_registry_mock, hass
    ):
        """Test humidity averaging ignores invalid sensor values."""
        entities = entity_registry_mock.entities.copy()
        entities["sensor.bedroom_humidity_2"] = mock_registry_entry_factory(
            "sensor.bedroom_humidity_2",
            area_id="bedroom",
            original_device_class="humidity",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "sensor.bedroom_humidity": State(
                    "sensor.bedroom_humidity",
                    "65.0",
                    attributes={"device_class": "humidity"},
                ),
                "sensor.bedroom_humidity_2": State(
                    "sensor.bedroom_humidity_2",
                    "unknown",  # Invalid
                    attributes={"device_class": "humidity"},
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        result = area_manager.get_area_humidity("bedroom")

        # Should only use valid sensor
        assert result == 65.0

    def test_sun_elevation_with_missing_elevation_attribute(self, area_manager, hass):
        """Test sun elevation when elevation attribute is missing."""
        sun_state = State("sun.sun", "above_horizon", attributes={})
        hass.states.get = MagicMock(return_value=sun_state)

        result = area_manager.get_sun_elevation()

        assert result is None

    def test_sun_elevation_with_non_numeric_value(self, area_manager, hass):
        """Test sun elevation with non-numeric elevation value."""
        sun_state = State(
            "sun.sun", "above_horizon", attributes={"elevation": "invalid"}
        )
        hass.states.get = MagicMock(return_value=sun_state)

        result = area_manager.get_sun_elevation()

        assert result is None


class TestAreaManagerDeviceAreaLookup:
    """Test device-based area lookup for entities without direct area assignment."""

    def test_entity_without_area_but_with_device(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test entity lookup when entity has no area but device does."""
        # Create entity with device_id but no area_id
        test_entity = mock_registry_entry_factory(
            "sensor.test_sensor",
            device_id="device_123",
            original_device_class="temperature",
        )

        # Mock entity registry to return our test entity
        entity_registry_mock.async_get = MagicMock(return_value=test_entity)

        # Create mock device with area
        mock_device = MagicMock()
        mock_device.area_id = "living_room"
        device_registry_mock.async_get = MagicMock(return_value=mock_device)

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Should find area via device
        result = area_manager.get_entity_area("sensor.test_sensor")

        assert result == "living_room"
        entity_registry_mock.async_get.assert_called_with("sensor.test_sensor")
        device_registry_mock.async_get.assert_called_with("device_123")

    def test_entity_without_area_and_device_without_area(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test entity lookup when neither entity nor device has area."""
        # Create entity with device_id but no area_id
        test_entity = mock_registry_entry_factory(
            "sensor.test_sensor",
            device_id="device_123",
            original_device_class="temperature",
        )

        # Mock entity registry to return our test entity
        entity_registry_mock.async_get = MagicMock(return_value=test_entity)

        # Create mock device WITHOUT area
        mock_device = MagicMock()
        mock_device.area_id = None
        device_registry_mock.async_get = MagicMock(return_value=mock_device)

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Should return None when no area found
        result = area_manager.get_entity_area("sensor.test_sensor")

        assert result is None

    def test_entity_without_area_and_without_device(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test entity lookup when entity has no area and no device."""
        # Create entity without device_id and without area_id
        test_entity = mock_registry_entry_factory(
            "sensor.test_sensor", original_device_class="temperature"
        )

        # Mock entity_registry.async_get() to return our test entity
        entity_registry_mock.async_get.return_value = test_entity

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Should return None
        result = area_manager.get_entity_area("sensor.test_sensor")

        assert result is None


class TestAreaManagerInvalidStates:
    """Test handling of invalid states (unavailable, unknown, etc.)."""

    def test_presence_with_multiple_motion_sensors_some_unavailable(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test presence detection when some motion sensors are unavailable.

        Scenario: 3 motion sensors in garage
        - 2 sensors are unavailable
        - 1 sensor is on
        Expected: Presence should be detected (True)
        """
        # Add 2 more motion sensors to living_room
        entities = entity_registry_mock.entities.copy()
        entities["binary_sensor.living_room_motion_2"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_2",
            area_id="living_room",
            original_device_class="motion",
        )
        entities["binary_sensor.living_room_motion_3"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_3",
            area_id="living_room",
            original_device_class="motion",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "binary_sensor.living_room_motion": State(
                    "binary_sensor.living_room_motion", "unavailable"
                ),
                "binary_sensor.living_room_motion_2": State(
                    "binary_sensor.living_room_motion_2", "unavailable"
                ),
                "binary_sensor.living_room_motion_3": State(
                    "binary_sensor.living_room_motion_3", "on"
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Test presence detection
        result = area_manager.get_area_presence_binary("living_room")

        # Should detect presence because one valid sensor is "on"
        assert result["presence_detected"] is True

    def test_presence_with_all_motion_sensors_unavailable(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test presence detection when all motion sensors are unavailable.

        Scenario: 3 motion sensors in garage, all unavailable
        Expected: No presence detected (False)
        """
        # Add 2 more motion sensors to living_room
        entities = entity_registry_mock.entities.copy()
        entities["binary_sensor.living_room_motion_2"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_2",
            area_id="living_room",
            original_device_class="motion",
        )
        entities["binary_sensor.living_room_motion_3"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_3",
            area_id="living_room",
            original_device_class="motion",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            # All sensors unavailable
            return State(entity_id, "unavailable")

        hass.states.get = MagicMock(side_effect=get_state)

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Test presence detection
        result = area_manager.get_area_presence_binary("living_room")

        # Should NOT detect presence when all sensors are unavailable
        assert result["presence_detected"] is False

    def test_presence_with_mixed_invalid_states(
        self,
        mock_registry_entry_factory,
        hass,
        area_registry_mock,
        entity_registry_mock,
        device_registry_mock,
        monkeypatch,
    ):
        """Test presence detection with various invalid states.

        Scenario: 4 motion sensors with different invalid states + 1 valid "off"
        - 1 sensor is unknown
        - 1 sensor is unavailable
        - 1 sensor is undefined
        - 1 sensor is off (valid)
        Expected: No presence detected (False)
        """
        # Add 3 more motion sensors to living_room
        entities = entity_registry_mock.entities.copy()
        entities["binary_sensor.living_room_motion_2"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_2",
            area_id="living_room",
            original_device_class="motion",
        )
        entities["binary_sensor.living_room_motion_3"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_3",
            area_id="living_room",
            original_device_class="motion",
        )
        entities["binary_sensor.living_room_motion_4"] = mock_registry_entry_factory(
            "binary_sensor.living_room_motion_4",
            area_id="living_room",
            original_device_class="motion",
        )
        type(entity_registry_mock).entities = PropertyMock(return_value=entities)

        def get_state(entity_id):
            states = {
                "binary_sensor.living_room_motion": State(
                    "binary_sensor.living_room_motion", "unknown"
                ),
                "binary_sensor.living_room_motion_2": State(
                    "binary_sensor.living_room_motion_2", "unavailable"
                ),
                "binary_sensor.living_room_motion_3": State(
                    "binary_sensor.living_room_motion_3", "undefined"
                ),
                "binary_sensor.living_room_motion_4": State(
                    "binary_sensor.living_room_motion_4", "off"
                ),
            }
            return states.get(entity_id)

        hass.states.get = MagicMock(side_effect=get_state)

        monkeypatch.setattr(
            "homeassistant.helpers.area_registry.async_get",
            lambda h: area_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.entity_registry.async_get",
            lambda h: entity_registry_mock,
        )
        monkeypatch.setattr(
            "homeassistant.helpers.device_registry.async_get",
            lambda h: device_registry_mock,
        )

        area_manager = AreaManager(hass)

        # Test presence detection
        result = area_manager.get_area_presence_binary("living_room")

        # Should NOT detect presence (only valid sensor is "off")
        assert result["presence_detected"] is False
