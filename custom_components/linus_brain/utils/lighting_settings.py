"""
Brightness margin and exit delay of the automatic lighting app (issue #50, step 1).

The automatic lighting app carries two settings at the app level, read with the
app (cloud, then cache, then DEFAULT_AUTOLIGHT_APP):

- bright_margin_lux: while a light of the area is on, the area is bright again
  only above the dark threshold + this margin;
- exit_delay_seconds: delay before brightness turns the lights off.

A missing or None value gives the caller's default silently (an app from
before these settings). A value out of bounds or not a number gives the
default and one warning per value: the delay is at least 60 s, so clouds do
not bring the back and forth back; the margin is at least 0 and below
1 000 000, the bounds of the CHECK constraint of the migration.
"""

import logging
import math
from typing import Any

_LOGGER = logging.getLogger(__name__)

AUTOLIGHT_APP_ID = "automatic_lighting"
BRIGHT_MARGIN_KEY = "bright_margin_lux"
EXIT_DELAY_KEY = "exit_delay_seconds"
MIN_BRIGHT_MARGIN_LUX = 0.0
# exclusive, like the CHECK of migrations/2026-12-22_12-00_autolight_margin_delay
MAX_BRIGHT_MARGIN_LUX = 1_000_000.0
MIN_EXIT_DELAY_SECONDS = 60.0

# (key, repr of the value) already warned about: the margin is read at every
# environmental evaluation, one warning per bad value is enough
_warned: set[tuple[str, str]] = set()


def _read(
    app: Any,
    key: str,
    default: float,
    minimum: float,
    maximum: float | None = None,
) -> float:
    """Return the app's value for key if usable, else default.

    minimum is inclusive, maximum (if any) exclusive.
    """
    if not isinstance(app, dict):
        return default
    value = app.get(key)
    if value is None:
        return default
    usable = (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= minimum
        and (maximum is None or value < maximum)
    )
    if usable:
        return float(value)
    marker = (key, repr(value))
    if marker not in _warned:
        _warned.add(marker)
        expected = f">= {minimum:g}"
        if maximum is not None:
            expected += f" and < {maximum:.0f}"
        _LOGGER.warning(
            f"Automatic lighting: {key}={value!r} is out of bounds "
            f"(a number {expected} is expected), using the default {default:g}"
        )
    return default


def bright_margin_lux(app: Any, default: float) -> float:
    """The brightness margin (lux) the app gives, or default."""
    return _read(
        app, BRIGHT_MARGIN_KEY, default, MIN_BRIGHT_MARGIN_LUX, MAX_BRIGHT_MARGIN_LUX
    )


def exit_delay_seconds(app: Any, default: float) -> float:
    """The delay (seconds) before brightness turns the lights off, or default."""
    return _read(app, EXIT_DELAY_KEY, default, MIN_EXIT_DELAY_SECONDS)
