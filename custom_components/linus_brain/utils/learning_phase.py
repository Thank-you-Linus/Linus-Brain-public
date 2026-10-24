"""
Learning phase reminder shown in Home Assistant's Repairs panel.

The learning phase has one definition, written in const.py and repeated word
for word in PROMESSE.md / PROMISE.md and in the issues.learning_phase
translations: "The learning phase starts when you accept the trust contract
and lasts 28 days."

Key responsibilities:
- Compute the end of the phase from the consent date stored in the config
  entry (CONF_CONTRACT_ACCEPTED_AT + LEARNING_PHASE_DAYS), time alone
- While the phase lasts, raise a non-fixable Repairs issue that links the
  promise in the user's language, and remove it by itself at the end
- Treat an entry without a readable consent date as predating the consent:
  phase over, no issue, nothing written to the entry

Invariants:
- Setup is synchronous (no await, no I/O): it never delays the integration
  setup and does not depend on the cloud being reachable
- Creating and deleting the issue are idempotent, so a reload that arms a
  second timer has no visible effect
"""

import logging
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CONTRACT_ACCEPTED_AT,
    DOMAIN,
    LEARNING_PHASE_DAYS,
    PROMISE_SITE,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_TRANSLATION_KEY = "learning_phase"


def learning_phase_issue_id(entry: ConfigEntry) -> str:
    """Return the Repairs issue id of the learning phase of an entry."""
    return f"{ISSUE_TRANSLATION_KEY}_{entry.entry_id}"


def learning_phase_end(entry: ConfigEntry) -> datetime | None:
    """
    Return the end of the learning phase of an entry, or None.

    Args:
        entry: Config entry holding the consent date in its data

    Returns:
        The consent date plus LEARNING_PHASE_DAYS (timezone-aware), or None
        when the entry has no consent date or the date cannot be read
    """
    raw = entry.data.get(CONF_CONTRACT_ACCEPTED_AT)
    if not isinstance(raw, str):
        return None
    try:
        start = dt_util.parse_datetime(raw)
    except ValueError:
        return None
    if start is None or start.tzinfo is None:
        return None
    return start + timedelta(days=LEARNING_PHASE_DAYS)


@callback
def async_setup_learning_phase(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Show the learning phase reminder while the phase lasts.

    Synchronous on purpose: no await and no I/O, so it can run before any
    cloud call of the setup and never delays it.

    Args:
        hass: Home Assistant instance
        entry: Config entry being set up
    """
    issue_id = learning_phase_issue_id(entry)
    end = learning_phase_end(entry)

    if end is None:
        if entry.data.get(CONF_CONTRACT_ACCEPTED_AT) is not None:
            _LOGGER.warning(
                f"Unreadable trust contract acceptance date "
                f"{entry.data.get(CONF_CONTRACT_ACCEPTED_AT)!r}: "
                f"learning phase considered over"
            )
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    if dt_util.utcnow() >= end:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_TRANSLATION_KEY,
        translation_placeholders={
            "promise_site": PROMISE_SITE,
            "end_date": dt_util.as_local(end).date().isoformat(),
        },
    )
    _LOGGER.info(f"Learning phase in progress until {end.isoformat()}")

    @callback
    def _async_end_of_phase(_now: datetime) -> None:
        """Remove the reminder when the phase ends."""
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        _LOGGER.info("Learning phase over, reminder removed")

    @callback
    def _async_remove_issue() -> None:
        """Remove the reminder when the entry is unloaded."""
        ir.async_delete_issue(hass, DOMAIN, issue_id)

    entry.async_on_unload(async_track_point_in_utc_time(hass, _async_end_of_phase, end))
    entry.async_on_unload(_async_remove_issue)
