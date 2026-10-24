"""
Tests for the learning phase reminder and for the promise it links.

Key responsibilities:
- learning_phase_end: consent date + LEARNING_PHASE_DAYS, None without a
  readable, timezone-aware date
- The Repairs issue exists strictly before the end and never at the end, and
  disappears by itself when time alone reaches the end
- An entry without consent date, or with an unreadable one, raises no issue,
  writes nothing to the entry and logs no ERROR (a WARNING when unreadable)
- Unloading the entry removes the issue
- The trust contract stays at version "1"
- Promise <-> code: the canonical sentence built from LEARNING_PHASE_DAYS is
  word for word in PROMESSE.md, PROMISE.md and both translated descriptions,
  and every translation_key cited as available exists in entity.* of en.json
"""

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from ..const import (
    CONF_CONTRACT_ACCEPTED,
    CONF_CONTRACT_ACCEPTED_AT,
    CONF_CONTRACT_VERSION,
    CONF_SUPABASE_KEY,
    CONF_SUPABASE_URL,
    CONTRACT_URL_EN,
    CONTRACT_URL_FR,
    CONTRACT_VERSION,
    DOMAIN,
    LEARNING_PHASE_DAYS,
    PROMISE_SITE,
)
from ..utils.learning_phase import (
    async_setup_learning_phase,
    learning_phase_end,
    learning_phase_issue_id,
)

COMPONENT_DIR = Path(__file__).resolve().parents[1]
PROMESSE = COMPONENT_DIR / "PROMESSE.md"
PROMISE = COMPONENT_DIR / "PROMISE.md"
TRANSLATIONS_DIR = COMPONENT_DIR / "translations"

ACCEPTED_AT = "2026-09-30T10:00:00+00:00"
START = datetime.fromisoformat(ACCEPTED_AT)
END = START + timedelta(days=LEARNING_PHASE_DAYS)


def _ours(record: logging.LogRecord) -> bool:
    """
    Tell whether a log record comes from the integration.

    The package is imported as linus_brain by the tests and as
    custom_components.linus_brain by Home Assistant's loader.
    """
    return "linus_brain" in record.name.split(".")


def canonical_sentence(language: str) -> str:
    """Build the single definition of the learning phase from the code."""
    if language == "fr":
        return (
            "La phase d'apprentissage commence à l'acceptation du contrat de "
            f"confiance et dure {LEARNING_PHASE_DAYS} jours."
        )
    return (
        "The learning phase starts when you accept the trust contract and "
        f"lasts {LEARNING_PHASE_DAYS} days."
    )


def _translations(language: str) -> dict[str, Any]:
    """Load a translation file of the component."""
    return json.loads((TRANSLATIONS_DIR / f"{language}.json").read_text())


def _entry(hass: HomeAssistant, accepted_at: Any = ACCEPTED_AT) -> MockConfigEntry:
    """Register a real config entry, with or without a consent date."""
    data: dict[str, Any] = {
        CONF_SUPABASE_URL: "https://example.supabase.co",
        CONF_SUPABASE_KEY: "fake-key",
    }
    if accepted_at is not None:
        data.update(
            {
                CONF_CONTRACT_ACCEPTED: True,
                CONF_CONTRACT_VERSION: CONTRACT_VERSION,
                CONF_CONTRACT_ACCEPTED_AT: accepted_at,
            }
        )
    entry = MockConfigEntry(domain=DOMAIN, data=data, options={})
    entry.add_to_hass(hass)
    return entry


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    """Return the learning phase issue of an entry, if any."""
    return ir.async_get(hass).async_get_issue(DOMAIN, learning_phase_issue_id(entry))


def _integration_errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the ERROR records of the integration."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR and _ours(record)
    ]


class TestLearningPhaseEnd:
    """The end of the phase is computed from the consent date alone."""

    def test_end_is_consent_date_plus_phase(self, hass):
        """A consented entry ends LEARNING_PHASE_DAYS after its acceptance."""
        assert LEARNING_PHASE_DAYS == 28
        assert learning_phase_end(_entry(hass)) == END

    @pytest.mark.parametrize(
        "accepted_at",
        [None, "", "not a date", "2026-13-45T99:00:00+00:00", 12345],
    )
    def test_no_readable_date_means_no_end(self, hass, accepted_at):
        """Missing, unreadable or non-string dates give no end."""
        assert learning_phase_end(_entry(hass, accepted_at)) is None

    def test_naive_date_is_unreadable(self, hass):
        """config_flow stores an aware date: a naive one is not ours."""
        assert learning_phase_end(_entry(hass, "2026-09-30T10:00:00")) is None


class TestReminderBounds:
    """The reminder is shown strictly before the end, never at the end."""

    async def test_one_second_before_end_shows_issue(self, hass, freezer):
        """Setup at end - 1 s raises the translated, linked issue."""
        freezer.move_to(END - timedelta(seconds=1))
        entry = _entry(hass)

        async_setup_learning_phase(hass, entry)

        issue = _issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == "learning_phase"
        assert issue.is_fixable is False
        assert issue.is_persistent is False
        assert issue.severity is ir.IssueSeverity.WARNING
        assert issue.translation_placeholders == {
            "promise_site": PROMISE_SITE,
            "end_date": dt_util.as_local(END).date().isoformat(),
        }

    async def test_at_end_shows_no_issue(self, hass, freezer):
        """Setup exactly at the end raises nothing."""
        freezer.move_to(END)
        entry = _entry(hass)

        async_setup_learning_phase(hass, entry)

        assert _issue(hass, entry) is None

    async def test_setup_after_end_removes_a_leftover_issue(self, hass, freezer):
        """A reminder left from before the end is removed at the next setup."""
        entry = _entry(hass)
        freezer.move_to(END - timedelta(days=1))
        async_setup_learning_phase(hass, entry)
        assert _issue(hass, entry) is not None

        freezer.move_to(END + timedelta(days=1))
        async_setup_learning_phase(hass, entry)

        assert _issue(hass, entry) is None

    async def test_issue_disappears_by_itself_at_end(self, hass, freezer):
        """Only time moves: the issue goes away when the end is reached."""
        freezer.move_to(END - timedelta(minutes=1))
        entry = _entry(hass)
        async_setup_learning_phase(hass, entry)
        assert _issue(hass, entry) is not None

        freezer.move_to(END)
        async_fire_time_changed(hass, END)
        await hass.async_block_till_done()

        assert _issue(hass, entry) is None


class TestEntriesWithoutReadableDate:
    """Entries predating the consent: phase over, nothing shown or written."""

    async def test_entry_without_date_shows_nothing(self, hass, freezer, caplog):
        """A legacy entry raises no issue and logs nothing above INFO."""
        freezer.move_to(START)
        entry = _entry(hass, accepted_at=None)
        data_before = dict(entry.data)
        caplog.set_level(logging.DEBUG)

        async_setup_learning_phase(hass, entry)

        assert _issue(hass, entry) is None
        assert dict(entry.data) == data_before
        assert not [
            r for r in caplog.records if r.levelno >= logging.WARNING and _ours(r)
        ]

    async def test_unreadable_date_warns_but_never_errors(self, hass, freezer, caplog):
        """An unreadable date logs a WARNING, no ERROR, and writes nothing."""
        freezer.move_to(START)
        entry = _entry(hass, accepted_at="not a date")
        data_before = dict(entry.data)
        caplog.set_level(logging.DEBUG)

        async_setup_learning_phase(hass, entry)

        assert _issue(hass, entry) is None
        assert dict(entry.data) == data_before
        assert not _integration_errors(caplog)
        assert any(
            r.levelno == logging.WARNING and "not a date" in r.getMessage()
            for r in caplog.records
            if _ours(r)
        )


class TestUnload:
    """Unloading the entry removes the reminder and its timer."""

    async def test_unload_removes_issue(
        self, hass, freezer, expose_repo_integration, caplog
    ):
        """The issue is removed by the entry's unload callbacks."""
        freezer.move_to(START)
        entry = _entry(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        async_setup_learning_phase(hass, entry)
        assert _issue(hass, entry) is not None

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert _issue(hass, entry) is None

        # The timer was released too: reaching the end recreates nothing
        freezer.move_to(END)
        async_fire_time_changed(hass, END)
        await hass.async_block_till_done()
        assert _issue(hass, entry) is None
        assert not _integration_errors(caplog)


class TestTrustContractUnchanged:
    """The promise does not amend the contract consented to in version 1."""

    def test_contract_version_is_still_1(self):
        """CONTRACT_VERSION stays "1"."""
        assert CONTRACT_VERSION == "1"


class TestPromiseMatchesCode:
    """The promise documents and the translations say what the code does."""

    AVAILABLE_SECTIONS = {
        "fr": "## Disponible dès le jour 1",
        "en": "## Available from day 1",
    }
    LATER_SECTIONS = {
        "fr": f"## Après {LEARNING_PHASE_DAYS // 7} semaines de données",
        "en": f"## After {LEARNING_PHASE_DAYS // 7} weeks of data",
    }
    NOT_YET_SECTIONS = {
        "fr": "## Pas encore disponible",
        "en": "## Not available yet",
    }

    @staticmethod
    def _document(language: str) -> str:
        """Return the promise text of a language."""
        return (PROMESSE if language == "fr" else PROMISE).read_text()

    @staticmethod
    def _section(text: str, title: str) -> str:
        """Return the body of a level-2 section."""
        assert title in text, f"missing section {title!r}"
        return text.split(title, 1)[1].split("\n## ", 1)[0]

    @pytest.mark.parametrize("language", ["fr", "en"])
    def test_documents_hold_the_canonical_sentence(self, language):
        """The single definition is word for word in each promise."""
        assert canonical_sentence(language) in self._document(language)

    @pytest.mark.parametrize("language", ["fr", "en"])
    def test_descriptions_hold_the_canonical_sentence(self, language):
        """The single definition is word for word in each reminder."""
        description = _translations(language)["issues"]["learning_phase"]["description"]
        assert canonical_sentence(language) in description

    @pytest.mark.parametrize(
        ("language", "duration"),
        [
            ("fr", f"{LEARNING_PHASE_DAYS // 7} semaines"),
            ("en", f"{LEARNING_PHASE_DAYS // 7} weeks"),
        ],
    )
    def test_descriptions_give_the_phase_length_in_weeks(self, language, duration):
        """The \"after N weeks\" of each reminder follows LEARNING_PHASE_DAYS."""
        description = _translations(language)["issues"]["learning_phase"]["description"]
        assert duration in description

    @pytest.mark.parametrize("language", ["fr", "en"])
    def test_documents_have_the_three_sections(self, language):
        """Day 1, after N weeks, and not available yet, in that order."""
        text = self._document(language)
        positions = [
            text.index(sections[language])
            for sections in (
                self.AVAILABLE_SECTIONS,
                self.LATER_SECTIONS,
                self.NOT_YET_SECTIONS,
            )
        ]
        assert positions == sorted(positions)

    @pytest.mark.parametrize("language", ["fr", "en"])
    def test_documents_link_the_contract_as_a_separate_document(self, language):
        """Each promise links the contract page of its own language."""
        own, other = (
            (CONTRACT_URL_FR, CONTRACT_URL_EN)
            if language == "fr"
            else (CONTRACT_URL_EN, CONTRACT_URL_FR)
        )
        text = self._document(language)
        assert f"]({own})" in text
        assert other not in text

    @pytest.mark.parametrize("language", ["fr", "en"])
    def test_every_available_line_cites_an_existing_entity_key(self, language):
        """Each day-1 line names at least one translation_key of entity.*."""
        entity_keys = {
            key
            for platform in _translations("en")["entity"].values()
            for key in platform
        }
        section = self._section(
            self._document(language), self.AVAILABLE_SECTIONS[language]
        )
        lines = [line for line in section.splitlines() if line.startswith("- ")]
        assert len(lines) == 5
        for line in lines:
            cited = re.findall(r"`([^`]+)`", line)
            assert cited, f"no translation_key cited in: {line}"
            unknown = set(cited) - entity_keys
            assert not unknown, f"unknown translation_key {unknown} in: {line}"
