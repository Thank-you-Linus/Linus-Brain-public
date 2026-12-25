"""
Consent per data category (TK-996).

The trust contract is accepted once; on top of it, the home accepts or refuses
each refusable data category (const.CONSENT_CATEGORIES_REFUSABLE). This module
is the single reader of that consent.

Key responsibilities:
- Tell whether a category may be sent (category_accepted), read from the live
  entry.data on every call, so a change applies without a reload
- Record, in the same entry update as a withdrawal, when each category was
  withdrawn (with_withdrawals), and tell when it last was
  (category_withdrawn_at): the buffer drops what was queued before it
- Expose the live registry of refusable categories (refusable_categories), read
  at call time: the config and options flows build one box per category

Invariants:
- Fail closed: no accepted contract, a category outside the registry, or a
  category absent from entry.data[CONF_CONSENT_CATEGORIES] means refused.
- A category added later to the registry is therefore refused on every entry,
  existing ones included, until the home ticks its box.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .. import const


def refusable_categories() -> tuple[str, ...]:
    """
    Return the live registry of refusable data categories.

    Returns:
        The categories, in the order of their boxes
    """
    return tuple(const.CONSENT_CATEGORIES_REFUSABLE)


def category_accepted(entry: Any, category: str) -> bool:
    """
    Tell whether the home accepted to send a data category.

    Args:
        entry: Config entry (None: nothing is accepted)
        category: Category key of the registry

    Returns:
        True only when the trust contract is accepted, the category is in the
        registry and the entry holds True for it
    """
    if entry is None:
        return False
    data = entry.data
    if data.get(const.CONF_CONTRACT_ACCEPTED) is not True:
        return False
    if category not in refusable_categories():
        return False
    categories = data.get(const.CONF_CONSENT_CATEGORIES)
    if not isinstance(categories, Mapping):
        return False
    return categories.get(category) is True


def with_withdrawals(
    data: Mapping[str, Any], categories: Mapping[str, Any]
) -> dict[str, Any]:
    """
    Return the entry data with new categories and their withdrawal marks.

    A category accepted in `data` and no longer accepted in `categories` gets
    its withdrawal mark set to now; the other marks are kept as they are. The
    caller writes the result in one entry update, so the mark is persisted
    with the refusal itself.

    Args:
        data: Current entry data
        categories: Categories about to be stored

    Returns:
        A copy of `data` holding `categories` and the updated marks
    """
    previous = data.get(const.CONF_CONSENT_CATEGORIES)
    previous = previous if isinstance(previous, Mapping) else {}
    marks = data.get(const.CONF_CONSENT_WITHDRAWN_AT)
    marks = dict(marks) if isinstance(marks, Mapping) else {}
    now = dt_util.utcnow().isoformat()
    for category, accepted in previous.items():
        if accepted is True and categories.get(category) is not True:
            marks[category] = now
    updated = {**data, const.CONF_CONSENT_CATEGORIES: dict(categories)}
    if marks:
        updated[const.CONF_CONSENT_WITHDRAWN_AT] = marks
    return updated


def category_withdrawn_at(entry: Any, category: str) -> datetime | None:
    """
    Tell when the home last withdrew a data category.

    Args:
        entry: Config entry (None: never withdrawn)
        category: Category key of the registry

    Returns:
        The aware datetime of the last withdrawal, None if it never was. A
        mark present but unreadable fails closed: now, so nothing buffered
        so far may leave
    """
    if entry is None:
        return None
    marks = entry.data.get(const.CONF_CONSENT_WITHDRAWN_AT)
    if not isinstance(marks, Mapping) or category not in marks:
        return None
    value = marks.get(category)
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if parsed is None or parsed.tzinfo is None:
        return dt_util.utcnow()
    return parsed
