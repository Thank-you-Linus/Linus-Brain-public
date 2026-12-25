"""
Linus Brain's recent light actions per area, to mark the manual actions that
correct them (TK-992).

A manual light action does not mean the same thing whether it undoes what
Linus Brain just did (Brain was wrong) or not (a spontaneous preference). Each
manual action sent to the cloud carries `is_brain_correction`, computed here.

Key responsibilities:
- BrainActionLog.record: keep, per area, the last light action of Linus Brain
  observed (turn_on, turn_off or brightness), its time and the id of the
  Brain call that caused it; each record replaces the previous one of the
  area, so memory holds one entry per area, purged when read once it is older
  than BRAIN_CORRECTION_WINDOW_SECONDS — except a brightness change caused by
  the same call as the entry in place, which keeps that entry: one call that
  turns a light on reports off -> on, then often on -> on as the light reaches
  its commanded brightness (a transition, a device reporting in two steps),
  and that call stays a turn_on;
- BrainActionLog.is_correction: tell whether a manual action of an area, at a
  given time, goes against that last action of Linus Brain within the window
  (inclusive, 0 <= at - t <= BRAIN_CORRECTION_WINDOW_SECONDS); a Brain action
  later than `at` never counts;
- BrainActionLog.now: the log's clock (time.monotonic by default, read at each
  call), so a gesture grouped over several seconds can be dated at its start.

Opposite gestures, compared with the area's last Brain action only:
- a manual turn_off corrects a Brain turn_on;
- a manual turn_on corrects a Brain turn_off;
- a manual brightness corrects a Brain turn_on or brightness;
- color and color_temp never correct anything; a gesture in the same direction
  (turning on what Brain just turned on, turning off after Brain dimmed) is
  not a correction.

Accepted risks:
- the comparison is per area, not per light: turning off one lamp of an area
  where Brain just turned another one on is marked (false positive);
- the log lives in memory only and nothing of it leaves Home Assistant: a
  restart of Home Assistant forgets it;
- a Brain command whose state change arrives more than 5 s after its call,
  without the call's Context, is not recognized as Brain's
  (ActionExecutor.own_command_id, issue #49), so it is not recorded.
- the purge on read goes by the current time: a grouped adjustment that
  started within the window is still judged against the entry, unless another
  manual action of the same area was read after the window and purged it first
  (a false negative, at the very end of the window only).
"""

import time
from collections.abc import Callable

from ..const import BRAIN_CORRECTION_WINDOW_SECONDS

BRAIN_TURN_ON = "turn_on"
BRAIN_TURN_OFF = "turn_off"
BRAIN_BRIGHTNESS = "brightness"

# Manual action type -> the Brain actions it goes against
_CORRECTS: dict[str, frozenset[str]] = {
    "turn_off": frozenset({BRAIN_TURN_ON}),
    "turn_on": frozenset({BRAIN_TURN_OFF}),
    "brightness": frozenset({BRAIN_TURN_ON, BRAIN_BRIGHTNESS}),
}


class BrainActionLog:
    """The last light action of Linus Brain per area, in memory."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        """
        Args:
            clock: seconds (default: time.monotonic, read at each call)
        """
        self._clock = clock or (lambda: time.monotonic())
        # area id -> (kind, time, call id) of Linus Brain's last light action
        self._last: dict[str, tuple[str, float, str | None]] = {}

    def now(self) -> float:
        """The log's clock, in seconds."""
        return self._clock()

    def record(self, area_id: str, kind: str, command_id: str | None = None) -> None:
        """
        Record a light action of Linus Brain in an area, now.

        A brightness change caused by the same call as the area's entry in
        place is not a new action: the entry (its kind and time) is kept.

        Args:
            area_id: The area of the light
            kind: turn_on, turn_off or brightness
            command_id: The id of the Brain call that caused it
                (ActionExecutor.own_command_id)
        """
        last = self._last.get(area_id)
        if (
            kind == BRAIN_BRIGHTNESS
            and command_id is not None
            and last is not None
            and last[2] == command_id
        ):
            return
        self._last[area_id] = (kind, self._clock(), command_id)

    def is_correction(
        self, area_id: str, action_type: str, at: float | None = None
    ) -> bool:
        """
        Tell whether a manual action corrects Linus Brain's last one there.

        Args:
            area_id: The area of the manual action
            action_type: Its type (turn_on, turn_off, brightness, color_temp,
                color)
            at: When it started on the log's clock (default: now)

        Returns:
            True if the area's last Brain action happened 0 to
            BRAIN_CORRECTION_WINDOW_SECONDS seconds before `at` and the manual
            action goes against it
        """
        now = self._clock()
        last = self._last.get(area_id)
        if last is None:
            return False
        kind, recorded_at, _ = last
        if at is None:
            at = now
        corrects = 0 <= at - recorded_at <= BRAIN_CORRECTION_WINDOW_SECONDS and (
            kind in _CORRECTS.get(action_type, frozenset())
        )
        # Purge on read, once the entry is out of the window now: judged from
        # `at` first, so a grouped adjustment that started within the window
        # and is read just after it still counts
        if now - recorded_at > BRAIN_CORRECTION_WINDOW_SECONDS:
            del self._last[area_id]
        return corrects
