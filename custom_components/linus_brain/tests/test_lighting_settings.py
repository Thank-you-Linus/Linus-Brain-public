"""
Tests of utils/lighting_settings.py: the brightness margin and the exit delay
of the automatic lighting app (issue #50, step 1).

- A value of the app within bounds is applied.
- A missing or None value gives the default, without a warning.
- A value out of bounds or not a number gives the default and one warning per
  value: delay at least 60 s, margin at least 0 and below 1 000 000.
- DEFAULT_AUTOLIGHT_APP carries today's values (130 lx, 300 s).
"""

import logging
import math

import pytest

from ..const import (
    BRIGHT_MARGIN_LUX,
    DEFAULT_AUTOLIGHT_APP,
    ENVIRONMENTAL_EXIT_DELAY_SECONDS,
)
from ..utils import lighting_settings
from ..utils.lighting_settings import bright_margin_lux, exit_delay_seconds


def _warnings(caplog):
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name.endswith("lighting_settings")
    ]


class TestValueFromTheApp:
    """A value within bounds is applied, as a float."""

    def test_margin_and_delay_applied(self, caplog):
        app = {"bright_margin_lux": 50, "exit_delay_seconds": 120}

        assert bright_margin_lux(app, 130.0) == 50.0
        assert exit_delay_seconds(app, 300) == 120.0
        assert _warnings(caplog) == []

    @pytest.mark.parametrize(
        ("reader", "key", "value"),
        [
            pytest.param(bright_margin_lux, "bright_margin_lux", 0, id="margin-0"),
            pytest.param(exit_delay_seconds, "exit_delay_seconds", 60, id="delay-60"),
            pytest.param(
                bright_margin_lux, "bright_margin_lux", 12.5, id="margin-float"
            ),
            pytest.param(
                bright_margin_lux,
                "bright_margin_lux",
                999_999.99,
                id="margin-below-max",
            ),
        ],
    )
    def test_bounds_are_inclusive(self, reader, key, value, caplog):
        """The bounds themselves are usable values."""
        assert reader({key: value}, 999.0) == float(value)
        assert _warnings(caplog) == []


class TestMissingValueGivesTheDefault:
    """An app from before these settings changes nothing, silently."""

    @pytest.mark.parametrize(
        "app",
        [
            pytest.param({}, id="keys-missing"),
            pytest.param(
                {"bright_margin_lux": None, "exit_delay_seconds": None}, id="null"
            ),
            pytest.param(None, id="no-app"),
            pytest.param("not-a-dict", id="app-not-a-dict"),
        ],
    )
    def test_default_without_warning(self, app, caplog):
        assert bright_margin_lux(app, 130.0) == 130.0
        assert exit_delay_seconds(app, 300) == 300
        assert _warnings(caplog) == []


class TestOutOfBoundsGivesTheDefault:
    """An unusable value gives the default and a warning naming it."""

    @pytest.mark.parametrize(
        ("reader", "key", "value", "default"),
        [
            pytest.param(
                exit_delay_seconds, "exit_delay_seconds", 30, 300, id="delay-30"
            ),
            pytest.param(
                exit_delay_seconds, "exit_delay_seconds", 59.9, 300, id="delay-59.9"
            ),
            pytest.param(
                exit_delay_seconds, "exit_delay_seconds", 0, 300, id="delay-0"
            ),
            pytest.param(
                bright_margin_lux, "bright_margin_lux", -10, 130.0, id="margin-minus-10"
            ),
            pytest.param(
                bright_margin_lux, "bright_margin_lux", math.nan, 130.0, id="margin-nan"
            ),
            pytest.param(
                bright_margin_lux, "bright_margin_lux", math.inf, 130.0, id="margin-inf"
            ),
            pytest.param(
                bright_margin_lux,
                "bright_margin_lux",
                1_000_000,
                130.0,
                id="margin-max-excluded",
            ),
            pytest.param(
                bright_margin_lux,
                "bright_margin_lux",
                1e12,
                130.0,
                id="margin-above-max",
            ),
            pytest.param(
                bright_margin_lux, "bright_margin_lux", "130", 130.0, id="margin-text"
            ),
            pytest.param(
                exit_delay_seconds, "exit_delay_seconds", True, 300, id="delay-bool"
            ),
            pytest.param(
                exit_delay_seconds, "exit_delay_seconds", [120], 300, id="delay-list"
            ),
        ],
    )
    def test_default_and_warning(self, reader, key, value, default, caplog):
        assert reader({key: value}, default) == default

        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert key in warnings[0].getMessage()
        assert repr(value) in warnings[0].getMessage()

    def test_one_warning_per_value(self, caplog):
        """Read at every evaluation, a bad value warns once; another value warns again."""
        for _ in range(5):
            assert exit_delay_seconds({"exit_delay_seconds": 30}, 300) == 300
        assert len(_warnings(caplog)) == 1

        assert exit_delay_seconds({"exit_delay_seconds": 10}, 300) == 300
        assert len(_warnings(caplog)) == 2

    def test_reset_fixture_forgets_the_warnings(self):
        """The autouse fixture of conftest starts each test with no warned value."""
        assert lighting_settings._warned == set()


class TestDefaultApp:
    """The embedded fallback app carries today's values."""

    def test_default_app_carries_today_values(self):
        assert DEFAULT_AUTOLIGHT_APP["bright_margin_lux"] == BRIGHT_MARGIN_LUX == 130
        assert (
            DEFAULT_AUTOLIGHT_APP["exit_delay_seconds"]
            == ENVIRONMENTAL_EXIT_DELAY_SECONDS
            == 300
        )

    def test_default_app_values_are_within_bounds(self, caplog):
        assert bright_margin_lux(DEFAULT_AUTOLIGHT_APP, -1.0) == 130.0
        assert exit_delay_seconds(DEFAULT_AUTOLIGHT_APP, -1.0) == 300.0
        assert _warnings(caplog) == []
