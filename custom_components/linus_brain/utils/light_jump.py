"""
Lux jump of a turn-on made by Linus Brain (issue #50, step 2, TK-956), and the
brightness margin learned from it per area, locally (TK-990).

Key responsibilities:
- LightJumpMeter: measures the lux jump of Linus Brain's own turn-ons;
- LightJumpStore: keeps each area's last LIGHT_JUMP_KEPT jumps in Home
  Assistant (utils/local_storage.py, key linus_brain.light_jumps), so they
  survive a restart, and gives the area's margin;
- margin_from_jumps: the margin of a list of jumps, with exactly the rule the
  cloud applied until TK-990 (median * 1.25 rounded up to 0.1 lx, from 5 jumps).

Knowing that the lamps were turned on never comes from a lux
variation (decision of Julien, 2026-12-23): it comes from the lights' state
and from the Context of the change, which must be one of Linus Brain's own
calls (ActionExecutor.own_command_id). A turn-on by someone else, or of an
unknown origin, is never measured. The lux jump only gives the size of the
lamps' contribution, once the turn-on is known.

A measure, per area:

1. opens on a turn-on (off -> on) of a light of the area, caused by Linus
   Brain, while every other light of the area is off; the area has an
   illuminance reading, and it stayed within +/- LIGHT_JUMP_STABLE_TOLERANCE_LUX
   of that reading for LIGHT_JUMP_STABLE_SECONDS before the turn-on (natural
   light stable): the reading in force when that time began counts too, so a
   single step of natural light in it is not stable. Since no state change
   means no new reading, an area with no reading at all is stable, provided the
   meter has been listening that long; an area whose first reading falls in
   that time is not (the value before it is unknown);
2. lets the other turn-ons of the same command through for
   LIGHT_JUMP_GROUP_SECONDS: its other lights, whose Context is the same
   Linus Brain call (own_command_id equal to the one that opened it). Any other
   turn-on or turn-off of a light of the area until the window closes cancels
   it (a turn-off, a turn-on by someone else, by another Linus Brain call even
   within those seconds, a late one). A brightness or color change of a light already on, or a
   light leaving unavailable, never reaches the meter (EventListener filters
   them) and does not cancel it;
3. closes LIGHT_JUMP_WINDOW_SECONDS after the turn-on: with at least one
   illuminance reading after the turn-on, the jump is the last reading minus
   the reading before the turn-on; a jump > 0 is handed to on_jump. Without a
   new reading, or with a jump <= 0, nothing is measured.

A light group (a state whose attributes list `entity_id`: Linus Dashboard's
area group, a Home Assistant or Hue group) never decides, as in
RuleEngine: its members do. Linus Dashboard's group follows its members with a
fresh Context, a Home Assistant group writes its state before the member's
event reaches Brain; counting either would cancel or refuse every measure of
an area holding one.

Nothing of it leaves Home Assistant (decision of Julien, 2026-12-24, TK-990):
the jumps are kept and the margin is computed on the spot, with or without the
trust contract accepted. Until TK-990 the cloud received each jump with the
area id and computed the margin (a cloud function, withdrawn).
"""

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Context, HomeAssistant, State, callback
from homeassistant.helpers.event import async_call_later

from ..const import (
    DOMAIN,
    LIGHT_JUMP_GROUP_SECONDS,
    LIGHT_JUMP_KEPT,
    LIGHT_JUMP_MIN_SAMPLES,
    LIGHT_JUMP_SAFETY_FACTOR,
    LIGHT_JUMP_STABLE_SECONDS,
    LIGHT_JUMP_STABLE_TOLERANCE_LUX,
    LIGHT_JUMP_WINDOW_SECONDS,
)
from .local_storage import LocalStorage

if TYPE_CHECKING:
    from .area_manager import AreaManager

_LOGGER = logging.getLogger(__name__)

# The .storage key of the jumps (TK-990), next to linus_brain.rules
LIGHT_JUMPS_STORAGE_KEY = f"{DOMAIN}.light_jumps"
# A jump is kept only inside ]0, MAX_JUMP_LUX[ and finite: what the CHECK of the
# withdrawn cloud table refused is never kept either
MAX_JUMP_LUX = 1_000_000

# Cancels a scheduled call
Cancel = Callable[[], None]


@dataclass
class _Measure:
    """A measure in progress in an area."""

    opened_at: float
    baseline_lux: float
    command_id: str
    cancel_close: Cancel
    readings_after: list[float] = field(default_factory=list)


class LightJumpMeter:
    """Measures the lux jump of Linus Brain's own turn-ons, per area."""

    def __init__(
        self,
        read_lux: Callable[[str], float | None],
        area_lights: Callable[[str], list[str]],
        light_state: Callable[[str], State | None],
        own_command: Callable[[Context | None], str | None],
        on_jump: Callable[[str, float], None],
        call_later: Callable[[float, Callable[[], None]], Cancel],
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        Args:
            read_lux: area id -> the area's illuminance now (None: no sensor)
            area_lights: area id -> the light entity ids of the area
            light_state: entity id -> its current state
            own_command: ActionExecutor.own_command_id (None: not Linus Brain's)
            on_jump: receives (area id, jump in lux) of a finished measure
            call_later: (delay, callback) -> cancel, schedules the closing
            clock: seconds (default: time.monotonic, read at each call)
        """
        self._read_lux = read_lux
        self._area_lights = area_lights
        self._light_state = light_state
        self._own_command = own_command
        self._on_jump = on_jump
        self._call_later = call_later
        self._clock = clock or (lambda: time.monotonic())
        self._started_at = self._clock()
        # area id -> (time, area illuminance) of the readings of the last
        # LIGHT_JUMP_STABLE_SECONDS
        self._readings: dict[str, deque[tuple[float, float]]] = {}
        self._measures: dict[str, _Measure] = {}

    def illuminance_changed(self, area_id: str) -> None:
        """An illuminance sensor of the area changed: record the area's reading."""
        lux = self._read_lux(area_id)
        if lux is None:
            return
        now = self._clock()
        readings = self._readings.setdefault(area_id, deque())
        readings.append((now, lux))
        # Keep the last reading older than the window: it was in force when
        # the window began
        while len(readings) >= 2 and readings[1][0] <= now - LIGHT_JUMP_STABLE_SECONDS:
            readings.popleft()
        measure = self._measures.get(area_id)
        if measure is not None and now > measure.opened_at:
            measure.readings_after.append(lux)

    def light_changed(
        self,
        entity_id: str,
        area_id: str,
        new_state: State,
        old_state: State | None,
        context: Context | None,
    ) -> None:
        """A light of the area changed state (EventListener._async_light_changed)."""
        if _is_group(new_state):
            return
        now = self._clock()
        command_id = (
            self._own_command(context)
            if old_state is not None
            and old_state.state == STATE_OFF
            and new_state.state == STATE_ON
            else None
        )
        measure = self._measures.get(area_id)
        if measure is not None:
            if (
                command_id == measure.command_id
                and now - measure.opened_at <= LIGHT_JUMP_GROUP_SECONDS
            ):
                return
            self._cancel(area_id, f"{entity_id} changed during the measure")
            return
        if command_id is None:
            return
        if self._other_light_on(area_id, entity_id):
            _LOGGER.debug(f"Light jump {area_id}: another light was already on")
            return
        baseline = self._stable_baseline(area_id, now)
        if baseline is None:
            return
        self._measures[area_id] = _Measure(
            opened_at=now,
            baseline_lux=baseline,
            command_id=command_id,
            cancel_close=self._call_later(
                LIGHT_JUMP_WINDOW_SECONDS, lambda: self._close(area_id)
            ),
        )
        _LOGGER.debug(f"Light jump {area_id}: measure opened at {baseline} lx")

    def _other_light_on(self, area_id: str, entity_id: str) -> bool:
        for other in self._area_lights(area_id):
            if other == entity_id:
                continue
            state = self._light_state(other)
            if state is not None and state.state == STATE_ON and not _is_group(state):
                return True
        return False

    def _stable_baseline(self, area_id: str, now: float) -> float | None:
        """The area's reading before the turn-on, if natural light was stable."""
        if now - self._started_at < LIGHT_JUMP_STABLE_SECONDS:
            _LOGGER.debug(f"Light jump {area_id}: listening for too short a time")
            return None
        readings = self._readings.get(area_id)
        if not readings:
            # No change since the meter listens: the current state is the reading
            return self._read_lux(area_id)
        cutoff = now - LIGHT_JUMP_STABLE_SECONDS
        older = [lux for when, lux in readings if when <= cutoff]
        if not older:
            _LOGGER.debug(f"Light jump {area_id}: value before the window unknown")
            return None
        # The reading in force when the window began, then each one in it
        considered = [older[-1]] + [lux for when, lux in readings if when > cutoff]
        baseline = considered[-1]
        if any(
            abs(lux - baseline) > LIGHT_JUMP_STABLE_TOLERANCE_LUX for lux in considered
        ):
            _LOGGER.debug(f"Light jump {area_id}: natural light not stable")
            return None
        return baseline

    def _cancel(self, area_id: str, reason: str) -> None:
        measure = self._measures.pop(area_id, None)
        if measure is not None:
            measure.cancel_close()
            _LOGGER.debug(f"Light jump {area_id}: measure cancelled, {reason}")

    def _close(self, area_id: str) -> None:
        measure = self._measures.pop(area_id, None)
        if measure is None:
            return
        if not measure.readings_after:
            _LOGGER.debug(f"Light jump {area_id}: no reading after the turn-on")
            return
        jump = round(measure.readings_after[-1] - measure.baseline_lux, 1)
        if jump <= 0:
            _LOGGER.debug(f"Light jump {area_id}: no jump ({jump} lx)")
            return
        _LOGGER.debug(f"Light jump {area_id}: {jump} lx")
        self._on_jump(area_id, jump)

    def shutdown(self) -> None:
        """Cancel every measure in progress (the entry unloads)."""
        for area_id in list(self._measures):
            self._cancel(area_id, "shutdown")


def _is_group(state: State) -> bool:
    """A light group: its members decide (as in RuleEngine)."""
    return bool(state.attributes.get("entity_id"))


def margin_from_jumps(jumps: list[float]) -> float | None:
    """
    The brightness margin (lux) of an area's jumps, or None below 5 jumps.

    Exactly the rule the cloud applied until TK-990
    (migrations/2026-12-23_00-00_light_jumps/migration.sql):
    - fewer than LIGHT_JUMP_MIN_SAMPLES jumps: None (the app's margin applies);
    - else, on the last LIGHT_JUMP_KEPT jumps, the median as
      percentile_cont(0.5) computes it in double precision: the middle value,
      or lo + 0.5 * (hi - lo) for an even count;
    - cast to numeric as PostgreSQL does (15 significant digits), then
      * LIGHT_JUMP_SAFETY_FACTOR, rounded UP to 0.1 lx, in Decimal.

    The Decimal step is load-bearing: for [50.1, 50.1, 50.1, 50.7, 50.7, 50.7]
    a float computation gives 63.1, the SQL rule (and this one) 63.0.
    """
    window = list(jumps)[-LIGHT_JUMP_KEPT:]
    if len(window) < LIGHT_JUMP_MIN_SAMPLES:
        return None
    ordered = sorted(float(jump) for jump in window)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        median = ordered[middle]
    else:
        lo, hi = ordered[middle - 1], ordered[middle]
        median = lo + 0.5 * (hi - lo)
    numeric = Decimal(f"{median:.15g}")
    tenths = (numeric * Decimal(LIGHT_JUMP_SAFETY_FACTOR) * 10).to_integral_value(
        ROUND_CEILING
    )
    return float(tenths / 10)


def _valid_jump(value: Any) -> bool:
    """A jump that can be kept: a finite number in ]0, MAX_JUMP_LUX[."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value) and 0 < value < MAX_JUMP_LUX


class LightJumpStore:
    """
    The jumps of each area, kept in Home Assistant (TK-990).

    Stored through LocalStorage under LIGHT_JUMPS_STORAGE_KEY, in its format:
    {"version": 1, "rules": {area_id: {"jumps": [jump, ...]}}}, at most
    LIGHT_JUMP_KEPT jumps per area, in order of arrival. Nothing is sent
    anywhere.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._local = LocalStorage(hass, storage_key=LIGHT_JUMPS_STORAGE_KEY)
        self._jumps: dict[str, list[float]] = {}

    async def async_load(self) -> None:
        """
        Read the stored jumps; an invalid entry is dropped.

        An unreadable file gives no jump (LocalStorage logs it), never an
        exception.
        """
        stored = await self._local.async_load()
        self._jumps = {}
        if not isinstance(stored, dict):
            _LOGGER.warning("Light jumps: stored data is not a mapping, ignored")
            return
        dropped = 0
        for area_id, entry in stored.items():
            raw = entry.get("jumps") if isinstance(entry, dict) else None
            if not isinstance(area_id, str) or not area_id or not isinstance(raw, list):
                dropped += 1
                continue
            jumps = [float(jump) for jump in raw if _valid_jump(jump)]
            dropped += len(raw) - len(jumps)
            if jumps:
                self._jumps[area_id] = jumps[-LIGHT_JUMP_KEPT:]
        if dropped:
            _LOGGER.warning(f"Light jumps: {dropped} invalid stored entries dropped")
        _LOGGER.debug(f"Light jumps loaded for {len(self._jumps)} areas")

    def add(self, area_id: str, jump_lux: float) -> None:
        """Keep a measured jump (the meter's on_jump), then save in the background."""
        if not area_id or not _valid_jump(jump_lux):
            _LOGGER.debug(f"Light jump {area_id}: {jump_lux} lx not kept")
            return
        jumps = self._jumps.setdefault(area_id, [])
        jumps.append(float(jump_lux))
        del jumps[:-LIGHT_JUMP_KEPT]
        snapshot = {area: {"jumps": list(kept)} for area, kept in self._jumps.items()}
        self._hass.async_create_task(self._local.async_save(snapshot))

    def jumps(self, area_id: str) -> list[float]:
        """The kept jumps of an area, oldest first."""
        return list(self._jumps.get(area_id, []))

    def margin(self, area_id: str) -> float | None:
        """The margin learned for the area, or None (fewer than 5 jumps)."""
        return margin_from_jumps(self._jumps.get(area_id, []))


def build_meter(
    hass: HomeAssistant,
    area_manager: "AreaManager",
    own_command: Callable[[Context | None], str | None],
    on_jump: Callable[[str, float], None],
) -> LightJumpMeter:
    """The meter of an entry, on Home Assistant's states and timers.

    on_jump is called synchronously with each measured jump
    (LightJumpStore.add).
    """

    def call_later(delay: float, action: Callable[[], None]) -> Cancel:
        @callback
        def _run(_now: Any) -> None:
            action()

        return async_call_later(hass, delay, _run)

    return LightJumpMeter(
        read_lux=area_manager.get_area_illuminance,
        area_lights=lambda area_id: area_manager.get_area_entities(
            area_id, domain="light"
        ),
        light_state=hass.states.get,
        own_command=own_command,
        on_jump=on_jump,
        call_later=call_later,
    )
