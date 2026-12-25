"""
Tests for Light Learning module.

Tests the capture of manual light actions and context collection
for AI-based learning of lighting preferences.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.core import Context, HomeAssistant, State

from ..utils.light_learning import LightLearning, _color_temp_mireds


@pytest.fixture
def mock_hass():
    """Mock Home Assistant instance."""
    hass = MagicMock(spec=HomeAssistant)
    return hass


@pytest.fixture
def mock_coordinator():
    """Mock coordinator with necessary attributes."""
    coordinator = MagicMock()
    coordinator.instance_id = "test-instance-uuid"
    coordinator.get_or_create_instance_id = AsyncMock(return_value="test-instance-uuid")
    coordinator.area_manager = MagicMock()
    coordinator.supabase_client = MagicMock()
    coordinator.supabase_client.send_light_action = AsyncMock(return_value=True)
    coordinator.activity_tracker = MagicMock()
    coordinator.activity_tracker.get_activity = MagicMock(return_value="presence")
    coordinator.activity_tracker.get_activity_duration = MagicMock(return_value=30.0)
    return coordinator


@pytest.fixture
def light_learning(mock_hass, mock_coordinator):
    """Create LightLearning instance with mocked dependencies."""
    return LightLearning(mock_hass, mock_coordinator)


class TestIsManualAction:
    """Tests for _is_manual_action method."""

    def test_manual_action_with_user_id(self, light_learning):
        """Test that action with user_id is detected as manual."""
        context = Context(user_id="test-user-123")
        assert light_learning._is_manual_action(context) is True

    def test_automated_action_without_user_id(self, light_learning):
        """Test that action without user_id is detected as automated."""
        context = Context()
        assert light_learning._is_manual_action(context) is False

    def test_automated_action_with_none_user_id(self, light_learning):
        """Test that explicit None user_id is detected as automated."""
        context = Context(user_id=None)
        assert light_learning._is_manual_action(context) is False


class TestDetermineActionType:
    """Tests for _determine_action_type method."""

    def test_turn_on_action(self, light_learning):
        """Test detection of turn_on action."""
        old_state = State("light.kitchen", "off", {})
        new_state = State("light.kitchen", "on", {})
        assert light_learning._determine_action_type(new_state, old_state) == "turn_on"

    def test_turn_off_action(self, light_learning):
        """Test detection of turn_off action."""
        old_state = State("light.kitchen", "on", {"brightness": 255})
        new_state = State("light.kitchen", "off", {})
        assert light_learning._determine_action_type(new_state, old_state) == "turn_off"

    def test_brightness_change(self, light_learning):
        """Test detection of brightness change."""
        old_state = State("light.kitchen", "on", {"brightness": 100})
        new_state = State("light.kitchen", "on", {"brightness": 200})
        assert (
            light_learning._determine_action_type(new_state, old_state) == "brightness"
        )

    def test_color_temp_change(self, light_learning):
        """Test detection of color temperature change."""
        old_state = State("light.kitchen", "on", {"brightness": 255, "color_temp": 300})
        new_state = State("light.kitchen", "on", {"brightness": 255, "color_temp": 400})
        assert (
            light_learning._determine_action_type(new_state, old_state) == "color_temp"
        )

    def test_color_change(self, light_learning):
        """Test detection of RGB color change."""
        old_state = State(
            "light.kitchen", "on", {"brightness": 255, "rgb_color": [255, 0, 0]}
        )
        new_state = State(
            "light.kitchen", "on", {"brightness": 255, "rgb_color": [0, 255, 0]}
        )
        assert light_learning._determine_action_type(new_state, old_state) == "color"

    def test_hs_color_change(self, light_learning):
        """Test detection of HS color change."""
        old_state = State(
            "light.kitchen", "on", {"brightness": 255, "hs_color": [120, 100]}
        )
        new_state = State(
            "light.kitchen", "on", {"brightness": 255, "hs_color": [240, 100]}
        )
        assert light_learning._determine_action_type(new_state, old_state) == "color"

    def test_turn_on_without_old_state(self, light_learning):
        """Test turn_on detection when old_state is None."""
        new_state = State("light.kitchen", "on", {"brightness": 255})
        assert light_learning._determine_action_type(new_state, None) == "turn_on"

    def test_no_change_detected(self, light_learning):
        """Test when no meaningful change is detected."""
        old_state = State("light.kitchen", "on", {"brightness": 255})
        new_state = State("light.kitchen", "on", {"brightness": 255})
        assert light_learning._determine_action_type(new_state, old_state) == "turn_on"

    def test_rgb_ct_light_in_color_temp_mode_is_color_temp(self, light_learning):
        """A temperature change recomputes rgb/hs: color_temp mode decides (TK-991)."""
        old_state = State(
            "light.kitchen",
            "on",
            {
                "color_mode": "color_temp",
                "color_temp_kelvin": 4000,
                "rgb_color": [255, 206, 166],
                "hs_color": [27.2, 34.9],
            },
        )
        new_state = State(
            "light.kitchen",
            "on",
            {
                "color_mode": "color_temp",
                "color_temp_kelvin": 2500,
                "rgb_color": [255, 159, 70],
                "hs_color": [28.6, 72.5],
            },
        )
        assert (
            light_learning._determine_action_type(new_state, old_state) == "color_temp"
        )

    def test_rgb_ct_light_in_color_mode_stays_color(self, light_learning):
        """Outside color_temp mode the rgb/hs change keeps classifying color."""
        old_state = State(
            "light.kitchen",
            "on",
            {"color_mode": "hs", "color_temp": 250, "hs_color": [0, 100]},
        )
        new_state = State(
            "light.kitchen",
            "on",
            {"color_mode": "hs", "color_temp": 400, "hs_color": [120, 100]},
        )
        assert light_learning._determine_action_type(new_state, old_state) == "color"

    def test_color_temp_mode_without_temperature_change_is_brightness(
        self, light_learning
    ):
        """color_temp mode alone does not make a brightness change color_temp."""
        old_state = State(
            "light.kitchen",
            "on",
            {"color_mode": "color_temp", "color_temp_kelvin": 4000, "brightness": 50},
        )
        new_state = State(
            "light.kitchen",
            "on",
            {"color_mode": "color_temp", "color_temp_kelvin": 4000, "brightness": 90},
        )
        assert (
            light_learning._determine_action_type(new_state, old_state) == "brightness"
        )

    def test_kelvin_only_temperature_change_is_color_temp(self, light_learning):
        """A light reporting kelvin only is read in mireds too."""
        old_state = State("light.kitchen", "on", {"color_temp_kelvin": 4000})
        new_state = State("light.kitchen", "on", {"color_temp_kelvin": 2500})
        assert (
            light_learning._determine_action_type(new_state, old_state) == "color_temp"
        )


class TestColorTempMireds:
    """Tests for _color_temp_mireds (TK-991)."""

    @pytest.mark.parametrize(
        ("attributes", "expected"),
        [
            ({"color_temp": 300}, 300),
            ({"color_temp": 300, "color_temp_kelvin": 2000}, 300),
            ({"color_temp_kelvin": 4000}, 250),
            ({"color_temp_kelvin": 2700}, 370),
            ({"color_temp_kelvin": 0}, None),
            ({"color_temp_kelvin": None}, None),
            ({}, None),
        ],
        ids=[
            "mireds",
            "mireds_first",
            "kelvin",
            "kelvin_rounded",
            "kelvin_zero",
            "kelvin_none",
            "none",
        ],
    )
    def test_reads_mireds_or_derives_them(self, attributes, expected):
        """color_temp first, else 1e6 / color_temp_kelvin when above zero."""
        assert _color_temp_mireds(State("light.kitchen", "on", attributes)) == expected

    def test_state_dict_carries_mireds_for_a_kelvin_light(self, light_learning):
        """The payload keeps its color_temp field, in mireds, no kelvin."""
        state = State(
            "light.kitchen", "on", {"brightness": 10, "color_temp_kelvin": 4000}
        )
        assert light_learning._build_state_dict(state) == {
            "state": "on",
            "brightness": 10,
            "color_temp": 250,
        }


class TestBuildStateDict:
    """Tests for _build_state_dict method."""

    def test_basic_on_state(self, light_learning):
        """Test building state dict for simple on state."""
        state = State("light.kitchen", "on", {})
        result = light_learning._build_state_dict(state)
        assert result == {"state": "on"}

    def test_state_with_brightness(self, light_learning):
        """Test building state dict with brightness."""
        state = State("light.kitchen", "on", {"brightness": 200})
        result = light_learning._build_state_dict(state)
        assert result == {"state": "on", "brightness": 200}

    def test_state_with_color_temp(self, light_learning):
        """Test building state dict with color temperature."""
        state = State("light.kitchen", "on", {"brightness": 255, "color_temp": 350})
        result = light_learning._build_state_dict(state)
        assert result == {"state": "on", "brightness": 255, "color_temp": 350}

    def test_state_with_rgb_color(self, light_learning):
        """Test building state dict with RGB color."""
        state = State(
            "light.kitchen", "on", {"brightness": 255, "rgb_color": [255, 128, 0]}
        )
        result = light_learning._build_state_dict(state)
        assert result == {
            "state": "on",
            "brightness": 255,
            "rgb_color": [255, 128, 0],
        }

    def test_state_with_hs_color(self, light_learning):
        """Test building state dict with HS color."""
        state = State(
            "light.kitchen", "on", {"brightness": 255, "hs_color": [120.0, 75.5]}
        )
        result = light_learning._build_state_dict(state)
        assert result == {"state": "on", "brightness": 255, "hs_color": [120.0, 75.5]}

    def test_off_state(self, light_learning):
        """Test building state dict for off state."""
        state = State("light.kitchen", "off", {})
        result = light_learning._build_state_dict(state)
        assert result == {"state": "off"}

    def test_all_attributes(self, light_learning):
        """Test building state dict with all attributes."""
        state = State(
            "light.kitchen",
            "on",
            {
                "brightness": 200,
                "color_temp": 400,
                "rgb_color": [255, 255, 255],
                "hs_color": [0, 0],
            },
        )
        result = light_learning._build_state_dict(state)
        assert result == {
            "state": "on",
            "brightness": 200,
            "color_temp": 400,
            "rgb_color": [255, 255, 255],
            "hs_color": [0, 0],
        }


@pytest.mark.asyncio
class TestCaptureLightAction:
    """Tests for capture_light_action method (full flow)."""

    async def test_skip_automated_action(self, light_learning, mock_coordinator):
        """Test that automated actions are skipped."""
        context = Context()
        new_state = State("light.kitchen", "on", {})
        old_state = State("light.kitchen", "off", {})

        await light_learning.capture_light_action(
            "light.kitchen", new_state, old_state, context
        )

        mock_coordinator.supabase_client.send_light_action.assert_not_called()

    async def test_skip_no_area(self, light_learning, mock_coordinator):
        """Test that actions without area assignment are skipped."""
        context = Context(user_id="test-user-123")
        new_state = State("light.kitchen", "on", {})
        old_state = State("light.kitchen", "off", {})

        mock_coordinator.area_manager.get_entity_area.return_value = None

        await light_learning.capture_light_action(
            "light.kitchen", new_state, old_state, context
        )

        mock_coordinator.supabase_client.send_light_action.assert_not_called()

    async def test_successful_capture_with_presence(
        self, light_learning, mock_coordinator
    ):
        """Test successful capture of manual action with presence context."""
        context = Context(user_id="test-user-123")
        new_state = State("light.kitchen", "on", {"brightness": 255})
        old_state = State("light.kitchen", "off", {})

        mock_area = Mock()
        mock_area.name = "kitchen"
        mock_coordinator.area_manager.get_entity_area.return_value = "kitchen"
        mock_coordinator.area_manager._area_registry.async_get_area.return_value = (
            mock_area
        )
        mock_coordinator.area_manager.get_area_presence_binary.return_value = True
        mock_coordinator.area_manager.get_area_illuminance.return_value = 150.0
        mock_coordinator.area_manager.get_sun_elevation.return_value = None

        with patch("linus_brain.utils.light_learning.dt_util") as mock_dt:
            mock_now = Mock()
            mock_now.hour = 19
            mock_now.weekday.return_value = 2
            mock_dt.now.return_value = mock_now

            await light_learning.capture_light_action(
                "light.kitchen", new_state, old_state, context
            )

        mock_coordinator.supabase_client.send_light_action.assert_called_once()
        call_args = mock_coordinator.supabase_client.send_light_action.call_args[0][0]

        assert call_args["instance_id"] == "test-instance-uuid"
        assert call_args["entity_id"] == "light.kitchen"
        assert call_args["area"] == "kitchen"
        assert call_args["action_type"] == "turn_on"
        assert call_args["new_state"] == {"state": "on", "brightness": 255}
        assert call_args["activity"] in ["none", "presence", "occupation"]
        assert "activity_duration" in call_args
        assert call_args["presence_detected"] is True
        assert call_args["illuminance"] == 150.0
        assert call_args["hour"] == 19
        assert call_args["day_of_week"] == 2

    async def test_successful_capture_with_sun_fallback(
        self, light_learning, mock_coordinator
    ):
        """Test successful capture using sun elevation fallback."""
        context = Context(user_id="test-user-123")
        new_state = State("light.kitchen", "off", {})
        old_state = State("light.kitchen", "on", {"brightness": 255})

        mock_coordinator.area_manager.get_entity_area.return_value = "kitchen"
        mock_coordinator.area_manager.get_area_presence_binary.return_value = False
        mock_coordinator.area_manager.get_area_illuminance.return_value = None
        mock_coordinator.area_manager.get_sun_elevation.return_value = -15.5

        with patch("linus_brain.utils.light_learning.dt_util") as mock_dt:
            mock_now = Mock()
            mock_now.hour = 7
            mock_now.weekday.return_value = 0
            mock_dt.now.return_value = mock_now

            await light_learning.capture_light_action(
                "light.kitchen", new_state, old_state, context
            )

        mock_coordinator.supabase_client.send_light_action.assert_called_once()
        call_args = mock_coordinator.supabase_client.send_light_action.call_args[0][0]

        assert call_args["action_type"] == "turn_off"
        assert call_args["new_state"] == {"state": "off"}
        assert call_args["presence_detected"] is False
        assert call_args["illuminance"] is None
        assert call_args["sun_elevation"] == -15.5

    async def test_brightness_change_capture(self, light_learning, mock_coordinator):
        """Test capturing brightness adjustment."""
        context = Context(user_id="test-user-123")
        old_state = State("light.bedroom", "on", {"brightness": 100})
        new_state = State("light.bedroom", "on", {"brightness": 50})

        mock_coordinator.area_manager.get_entity_area.return_value = "bedroom"
        mock_coordinator.area_manager.get_room_presence_binary.return_value = True
        mock_coordinator.area_manager.get_room_illuminance.return_value = 5.0
        mock_coordinator.area_manager.get_sun_elevation.return_value = None

        with patch("linus_brain.utils.light_learning.dt_util") as mock_dt:
            mock_now = Mock()
            mock_now.hour = 22
            mock_now.weekday.return_value = 6
            mock_dt.now.return_value = mock_now

            await light_learning.capture_light_action(
                "light.bedroom", new_state, old_state, context
            )

        call_args = mock_coordinator.supabase_client.send_light_action.call_args[0][0]
        assert call_args["action_type"] == "brightness"
        assert call_args["new_state"] == {"state": "on", "brightness": 50}

    async def test_error_handling(self, light_learning, mock_coordinator):
        """Test error handling during capture."""
        context = Context(user_id="test-user-123")
        new_state = State("light.kitchen", "on", {})
        old_state = State("light.kitchen", "off", {})

        mock_coordinator.area_manager.get_entity_area.return_value = "kitchen"
        mock_coordinator.area_manager.get_area_presence_binary.side_effect = Exception(
            "Test error"
        )

        await light_learning.capture_light_action(
            "light.kitchen", new_state, old_state, context
        )

        mock_coordinator.supabase_client.send_light_action.assert_not_called()

    async def test_timestamp_uses_ha_local_time_not_utc(
        self, light_learning, mock_coordinator
    ):
        """Fige la décision DTZ005 : `hour`/`day_of_week` sont en heure LOCALE HA.

        Ces deux champs partent vers Supabase comme features d'apprentissage.
        La correction `DTZ005` utilise délibérément `dt_util.now()` (fuseau de
        Home Assistant) et non `dt_util.utcnow()`, qui décalerait l'heure murale
        apprise de 1 à 2 h en France — et ici aussi le jour appris.
        """
        context = Context(user_id="test-user-123")
        new_state = State("light.kitchen", "on", {"brightness": 255})
        old_state = State("light.kitchen", "off", {})

        mock_coordinator.area_manager.get_entity_area.return_value = "kitchen"
        mock_coordinator.area_manager.get_area_presence_binary.return_value = True
        mock_coordinator.area_manager.get_area_illuminance.return_value = 10.0
        mock_coordinator.area_manager.get_sun_elevation.return_value = -20.0

        # Vendredi 2026-09-18 00:30 à Paris = jeudi 2026-09-17 22:30 UTC :
        # `hour` ET `day_of_week` divergent entre les deux conventions.
        local_now = datetime(2026, 9, 18, 0, 30, tzinfo=ZoneInfo("Europe/Paris"))
        assert local_now.astimezone(UTC).hour == 22
        assert local_now.astimezone(UTC).weekday() == 3

        with patch(
            "linus_brain.utils.light_learning.dt_util.now", return_value=local_now
        ):
            await light_learning.capture_light_action(
                "light.kitchen", new_state, old_state, context
            )

        mock_coordinator.supabase_client.send_light_action.assert_called_once()
        call_args = mock_coordinator.supabase_client.send_light_action.call_args[0][0]

        assert call_args["hour"] == 0
        assert call_args["day_of_week"] == 4


class TestCaptureBuffering:
    """Tests for buffering of unacknowledged light actions (TK-55)."""

    @pytest.fixture
    def buffered_coordinator(self, mock_coordinator):
        """Coordinator exposing a mocked light action buffer."""
        mock_coordinator.light_action_buffer = MagicMock()
        mock_coordinator.light_action_buffer.async_enqueue = AsyncMock()
        mock_coordinator.light_action_buffer.async_drop_queued_before = AsyncMock(
            return_value=0
        )
        area = Mock()
        area.name = "kitchen"
        mock_coordinator.area_manager.get_entity_area.return_value = "kitchen"
        mock_coordinator.area_manager._area_registry.async_get_area.return_value = area
        mock_coordinator.area_manager.get_area_presence_binary.return_value = True
        mock_coordinator.area_manager.get_area_illuminance.return_value = 150.0
        mock_coordinator.area_manager.get_sun_elevation.return_value = None
        return mock_coordinator

    async def _capture(self, light_learning):
        await light_learning.capture_light_action(
            "light.kitchen",
            State("light.kitchen", "on", {"brightness": 255}),
            State("light.kitchen", "off", {}),
            Context(user_id="test-user-123"),
        )

    async def test_acknowledged_action_is_not_buffered(
        self, light_learning, buffered_coordinator
    ):
        """An acknowledged send leaves the buffer untouched."""
        await self._capture(light_learning)

        buffered_coordinator.light_action_buffer.async_enqueue.assert_not_called()

    async def test_refused_send_is_buffered_once(
        self, light_learning, buffered_coordinator
    ):
        """send_light_action -> False buffers exactly one payload."""
        buffered_coordinator.supabase_client.send_light_action.return_value = False

        await self._capture(light_learning)

        buffer = buffered_coordinator.light_action_buffer
        buffer.async_enqueue.assert_awaited_once()
        payload = buffer.async_enqueue.call_args[0][0]
        assert payload["entity_id"] == "light.kitchen"

    async def test_raising_send_is_buffered_and_does_not_propagate(
        self, light_learning, buffered_coordinator
    ):
        """send_light_action raising buffers exactly one payload, no exception."""
        buffered_coordinator.supabase_client.send_light_action.side_effect = (
            aiohttp.ClientError()
        )

        await self._capture(light_learning)

        buffered_coordinator.light_action_buffer.async_enqueue.assert_awaited_once()

    async def test_get_pending_count_delegates_synchronously(
        self, light_learning, buffered_coordinator
    ):
        """LightLearning.get_pending_count() reads the buffer without awaiting."""
        buffered_coordinator.light_action_buffer.get_pending_count.return_value = 4

        assert light_learning.get_pending_count() == 4

    async def test_replay_returns_true_when_queue_empty_after_replay(
        self, light_learning, buffered_coordinator
    ):
        """The replay wrapper reports True once nothing remains pending."""
        buffer = buffered_coordinator.light_action_buffer
        buffer.async_replay_pending = AsyncMock(return_value=2)
        buffer.get_pending_count.return_value = 0

        assert await light_learning.async_replay_pending_actions() is True
        buffer.async_replay_pending.assert_awaited_once_with(
            buffered_coordinator.supabase_client.send_light_action
        )

    async def test_replay_returns_false_when_entries_remain(
        self, light_learning, buffered_coordinator
    ):
        """The replay wrapper reports False while entries remain pending."""
        buffer = buffered_coordinator.light_action_buffer
        buffer.async_replay_pending = AsyncMock(return_value=0)
        buffer.get_pending_count.return_value = 1

        assert await light_learning.async_replay_pending_actions() is False
