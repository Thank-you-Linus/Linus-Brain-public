"""
Tests for the Linus Brain config flow, including the trust contract consent.

Covers the installation journey:
- Opening the flow goes straight to the consent step: no address, no key,
  no network request (TK-194)
- A second entry for the same Home Assistant installation aborts with
  already_configured
- The consent must be explicitly ticked, then is stored versioned and dated
- The contract link follows the user's language: French page for French,
  English page for every other language
- The options flow never touches the stored consent
- One box per data category (TK-996) in consent, reauth_confirm and options,
  unticked at install; only the contract box is required
- The reauth flow asks for the consent again, without moving its first date
- Import is not supported; an entry without consent loads, sends nothing
  and starts the consent reauth
"""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import instance_id as ha_instance_id
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .. import async_setup_entry
from .. import coordinator as coordinator_module
from ..config_flow import LinusBrainConfigFlow, _build_options
from ..const import (
    CONF_CONSENT_CATEGORIES,
    CONF_CONTRACT_ACCEPTED,
    CONF_CONTRACT_ACCEPTED_AT,
    CONF_CONTRACT_VERSION,
    CONF_INACTIVE_TIMEOUT,
    CONFIG_ENTRY_VERSION,
    CONTRACT_SITE,
    CONTRACT_URL_EN,
    CONTRACT_URL_FR,
    CONTRACT_VERSION,
    DOMAIN,
)

FROZEN_NOW = "2026-09-30T10:00:00+00:00"
EARLIER_CONSENT = "2026-09-01T08:00:00+00:00"
# Every data category box left unticked (TK-996)
NONE_ACCEPTED = {"manual_actions": False}

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def expose_repo_integration(enable_custom_integrations):
    """
    Make Home Assistant's loader find this repository's integration.

    pytest-homeassistant-custom-component ships its own `custom_components`
    package, which shadows the repository one; its path is extended so that
    `linus_brain` is discovered and the real flow handler is used.
    """
    import custom_components

    root = str(REPO_ROOT / "custom_components")
    if root not in custom_components.__path__:
        custom_components.__path__.append(root)


async def _start_user_step(hass):
    """Open the flow: it must land directly on the consent step."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


class TestOpening:
    """Opening the flow asks for nothing but the consent."""

    async def test_opening_lands_on_consent_without_any_request(
        self, hass, enable_custom_integrations, aioclient_mock
    ):
        """No URL or key form, no HTTP request, no entry before consent."""
        result = await _start_user_step(hass)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "consent"
        assert list(result["data_schema"].schema) == [
            "accept_contract",
            "consent_manual_actions",
        ]
        assert aioclient_mock.call_count == 0
        assert hass.config_entries.async_entries(DOMAIN) == []

    @pytest.mark.parametrize("language", ["fr", "en"])
    async def test_texts_never_ask_for_an_address_or_a_key(
        self, hass, enable_custom_integrations, language
    ):
        """No translated text of the flow mentions a URL, a key or Supabase."""
        translations = await async_get_translations(hass, language, "config", [DOMAIN])
        texts = " ".join(translations.values()).lower()
        for word in ("supabase", "api key", "clé api", "clé d'api", "url du"):
            assert word not in texts, word

    async def test_unique_id_is_the_installation_id(
        self, hass, enable_custom_integrations
    ):
        """The entry is unique per Home Assistant installation."""
        result = await _start_user_step(hass)
        with patch(
            "custom_components.linus_brain.async_setup_entry", return_value=True
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"accept_contract": True}
            )
            await hass.async_block_till_done()

        assert result["result"].unique_id == await ha_instance_id.async_get(hass)
        assert result["result"].version == CONFIG_ENTRY_VERSION == 2

    async def test_already_configured_aborts(self, hass, enable_custom_integrations):
        """A second entry for the same installation aborts with already_configured."""
        MockConfigEntry(
            domain=DOMAIN,
            unique_id=await ha_instance_id.async_get(hass),
            version=CONFIG_ENTRY_VERSION,
            data={CONF_CONTRACT_ACCEPTED: True},
        ).add_to_hass(hass)

        result = await _start_user_step(hass)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"


class TestConsentStep:
    """The explicit, versioned consent."""

    async def test_unticked_box_is_refused(self, hass, enable_custom_integrations):
        """An unticked box re-shows the consent form with consent_required."""
        result = await _start_user_step(hass)
        assert result["step_id"] == "consent"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"accept_contract": False}
        )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "consent"
        assert result["errors"] == {"base": "consent_required"}
        assert hass.config_entries.async_entries(DOMAIN) == []

    async def test_consent_form_exposes_contract_placeholders(
        self, hass, enable_custom_integrations
    ):
        """The form carries the contract site and version as data only."""
        result = await _start_user_step(hass)

        assert result["description_placeholders"] == {
            "contract_site": CONTRACT_SITE,
            "contract_version": CONTRACT_VERSION,
        }

    async def test_ticked_box_creates_versioned_entry(
        self, hass, enable_custom_integrations
    ):
        """A ticked box creates the entry with the dated, versioned consent."""
        result = await _start_user_step(hass)

        with (
            freeze_time(FROZEN_NOW),
            patch("custom_components.linus_brain.async_setup_entry", return_value=True),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"accept_contract": True}
            )
            await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Linus Brain"
        assert result["data"] == {
            CONF_CONTRACT_ACCEPTED: True,
            CONF_CONTRACT_VERSION: "1",
            CONF_CONTRACT_ACCEPTED_AT: FROZEN_NOW,
            CONF_CONSENT_CATEGORIES: NONE_ACCEPTED,
        }
        assert result["options"] == _build_options({})
        assert result["options"][CONF_INACTIVE_TIMEOUT] == 60

    async def test_options_flow_keeps_consent(self, hass, enable_custom_integrations):
        """Submitting the options flow leaves the consent keys of data intact."""
        result = await _start_user_step(hass)
        with (
            freeze_time(FROZEN_NOW),
            patch("custom_components.linus_brain.async_setup_entry", return_value=True),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"accept_contract": True}
            )
            await hass.async_block_till_done()
        entry = result["result"]

        options_flow = await hass.config_entries.options.async_init(entry.entry_id)
        assert options_flow["type"] is FlowResultType.FORM
        with patch(
            "custom_components.linus_brain.async_setup_entry", return_value=True
        ):
            options_result = await hass.config_entries.options.async_configure(
                options_flow["flow_id"], {CONF_INACTIVE_TIMEOUT: 120}
            )
            await hass.async_block_till_done()

        assert options_result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_INACTIVE_TIMEOUT] == 120
        assert entry.data[CONF_CONTRACT_ACCEPTED] is True
        assert entry.data[CONF_CONTRACT_VERSION] == "1"
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == FROZEN_NOW

    async def test_consent_without_user_step_does_not_crash(
        self, hass, enable_custom_integrations
    ):
        """Calling the consent step directly (no user step) does not raise."""
        flow = LinusBrainConfigFlow()
        flow.hass = hass

        result = await flow.async_step_consent()

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "consent"


class TestConsentCategoryBoxes:
    """One box per data category, in consent, reauth_confirm and options (TK-996)."""

    CATEGORY_FIELDS = ["consent_manual_actions"]

    @staticmethod
    def _defaults(result) -> dict:
        return {str(key): key.default() for key in result["data_schema"].schema}

    async def test_install_boxes_are_unticked(self, hass, enable_custom_integrations):
        result = await _start_user_step(hass)

        defaults = self._defaults(result)
        assert [defaults[field] for field in self.CATEGORY_FIELDS] == [False]

    async def test_consent_required_only_depends_on_the_contract_box(
        self, hass, enable_custom_integrations
    ):
        """Every category ticked without the contract: refused."""
        result = await _start_user_step(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "accept_contract": False,
                "consent_manual_actions": True,
            },
        )

        assert result["errors"] == {"base": "consent_required"}
        assert hass.config_entries.async_entries(DOMAIN) == []

    async def test_every_category_refused_still_installs(
        self, hass, enable_custom_integrations
    ):
        result = await _start_user_step(hass)
        with patch(
            "custom_components.linus_brain.async_setup_entry", return_value=True
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    "accept_contract": True,
                    "consent_manual_actions": False,
                },
            )
            await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_CONSENT_CATEGORIES] == NONE_ACCEPTED

    async def test_ticked_boxes_are_stored(self, hass, enable_custom_integrations):
        result = await _start_user_step(hass)
        with patch(
            "custom_components.linus_brain.async_setup_entry", return_value=True
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {"accept_contract": True, "consent_manual_actions": True},
            )
            await hass.async_block_till_done()

        assert result["data"][CONF_CONSENT_CATEGORIES] == {"manual_actions": True}
        assert result["result"].minor_version == 2

    async def test_reauth_boxes_follow_the_entry_and_are_merged(
        self, hass, enable_custom_integrations
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=await ha_instance_id.async_get(hass),
            version=CONFIG_ENTRY_VERSION,
            minor_version=2,
            data={
                CONF_CONTRACT_ACCEPTED: False,
                CONF_CONTRACT_ACCEPTED_AT: EARLIER_CONSENT,
                CONF_CONSENT_CATEGORIES: {"manual_actions": False, "energy": True},
            },
        )
        entry.add_to_hass(hass)
        result = await entry.start_reauth_flow(hass)

        defaults = self._defaults(result)
        assert defaults["consent_manual_actions"] is False

        with patch.object(
            hass.config_entries, "async_reload", AsyncMock(return_value=True)
        ):
            await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {"accept_contract": True, "consent_manual_actions": True},
            )
            await hass.async_block_till_done()

        assert entry.data[CONF_CONSENT_CATEGORIES] == {
            "manual_actions": True,
            "energy": True,
        }
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == EARLIER_CONSENT

    async def test_options_boxes_write_the_data_once(
        self, hass, enable_custom_integrations
    ):
        """The options form shows the boxes; their answer lands in data only."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=await ha_instance_id.async_get(hass),
            version=CONFIG_ENTRY_VERSION,
            minor_version=2,
            data={
                CONF_CONTRACT_ACCEPTED: True,
                CONF_CONSENT_CATEGORIES: {"manual_actions": True},
            },
            options=_build_options({}),
        )
        entry.add_to_hass(hass)
        listener = AsyncMock()
        entry.add_update_listener(listener)

        form = await hass.config_entries.options.async_init(entry.entry_id)
        defaults = self._defaults(form)
        assert defaults["consent_manual_actions"] is True

        result = await hass.config_entries.options.async_configure(
            form["flow_id"],
            {"consent_manual_actions": False},
        )
        await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.data[CONF_CONSENT_CATEGORIES] == {"manual_actions": False}
        assert not {"consent_manual_actions"} & set(entry.options)
        assert entry.options == _build_options({})
        assert listener.await_count == 1


class TestContractLinkByLanguage:
    """
    The consent step links the contract page in the user's language.

    The frontend asks for the translations of the user's profile language, and
    Home Assistant fills every missing key from English. fr.json links the
    French page, en.json the English one: any language other than French falls
    back to the English text, hence to the English page. Home Assistant also
    drops a translation whose placeholders differ from English: these tests
    would catch the French text silently replaced by the English one.
    """

    async def _rendered_description(self, hass, language: str) -> str:
        """Render the consent description as a user in `language` sees it."""
        result = await _start_user_step(hass)
        translations = await async_get_translations(hass, language, "config", [DOMAIN])
        description = translations[
            f"component.{DOMAIN}.config.step.consent.description"
        ]
        for name, value in result["description_placeholders"].items():
            description = description.replace(f"{{{name}}}", value)
        return description

    def test_contract_urls(self):
        """Both pages of the contract are the addresses decided for version 1."""
        assert CONTRACT_URL_FR == (
            "https://thankyou-linus.com/contrat-de-confiance-linus-brain/"
        )
        assert CONTRACT_URL_EN == (
            "https://thankyou-linus.com/en/linus-brain-trust-contract/"
        )

    async def test_french_user_gets_french_page(self, hass, enable_custom_integrations):
        """A user in French is sent to the French page only."""
        description = await self._rendered_description(hass, "fr")

        assert f"[{CONTRACT_URL_FR}]({CONTRACT_URL_FR})" in description
        assert CONTRACT_URL_EN not in description

    @pytest.mark.parametrize("language", ["en", "de", "es", "nl"])
    async def test_other_languages_get_english_page(
        self, hass, enable_custom_integrations, language
    ):
        """Any language other than French is sent to the English page only."""
        description = await self._rendered_description(hass, language)

        assert f"[{CONTRACT_URL_EN}]({CONTRACT_URL_EN})" in description
        assert CONTRACT_URL_FR not in description


class TestReauth:
    """The consent reauth of an entry that lacks it."""

    async def _entry(self, hass, data):
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=await ha_instance_id.async_get(hass),
            version=CONFIG_ENTRY_VERSION,
            data=data,
            options=_build_options({}),
        )
        entry.add_to_hass(hass)
        return entry

    async def test_ticked_box_stores_consent_and_reloads(
        self, hass, enable_custom_integrations
    ):
        """Accepting stores the dated consent and reloads the entry."""
        entry = await self._entry(hass, {})
        result = await entry.start_reauth_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"
        assert result["description_placeholders"]["contract_version"] == (
            CONTRACT_VERSION
        )

        with (
            freeze_time(FROZEN_NOW),
            patch.object(
                hass.config_entries, "async_reload", AsyncMock(return_value=True)
            ) as reload,
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"accept_contract": True}
            )
            await hass.async_block_till_done()

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
        assert entry.data == {
            CONF_CONTRACT_ACCEPTED: True,
            CONF_CONTRACT_VERSION: CONTRACT_VERSION,
            CONF_CONTRACT_ACCEPTED_AT: FROZEN_NOW,
            CONF_CONSENT_CATEGORIES: NONE_ACCEPTED,
        }
        reload.assert_awaited_once_with(entry.entry_id)

    async def test_first_consent_date_is_kept(self, hass, enable_custom_integrations):
        """An earlier consent date is never overwritten by the reauth."""
        entry = await self._entry(
            hass,
            {CONF_CONTRACT_ACCEPTED: False, CONF_CONTRACT_ACCEPTED_AT: EARLIER_CONSENT},
        )
        result = await entry.start_reauth_flow(hass)
        with (
            freeze_time(FROZEN_NOW),
            patch.object(
                hass.config_entries, "async_reload", AsyncMock(return_value=True)
            ),
        ):
            await hass.config_entries.flow.async_configure(
                result["flow_id"], {"accept_contract": True}
            )
            await hass.async_block_till_done()

        assert entry.data[CONF_CONTRACT_ACCEPTED] is True
        assert entry.data[CONF_CONTRACT_ACCEPTED_AT] == EARLIER_CONSENT

    async def test_unticked_box_is_refused(self, hass, enable_custom_integrations):
        """An unticked box keeps the form and changes nothing."""
        entry = await self._entry(hass, {})
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"accept_contract": False}
        )

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "consent_required"}
        assert entry.data == {}


class TestImportAndMigration:
    """Import is refused; existing entries are untouched."""

    async def test_import_is_not_supported(self, hass, enable_custom_integrations):
        """Import aborts with import_not_supported and creates nothing."""
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_IMPORT},
            data={CONF_INACTIVE_TIMEOUT: 90},
        )

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "import_not_supported"
        assert hass.config_entries.async_entries(DOMAIN) == []

    async def test_entry_without_consent_sends_nothing_and_asks_again(
        self, hass, enable_custom_integrations, aioclient_mock
    ):
        """An entry without consent loads, sends nothing and starts the reauth."""
        assert LinusBrainConfigFlow.VERSION == CONFIG_ENTRY_VERSION

        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="ha-installation-uuid-0001",
            version=CONFIG_ENTRY_VERSION,
            data={},
            options={},
        )
        entry.add_to_hass(hass)
        hass.data["core.uuid"] = "ha-installation-uuid-0001"
        entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)

        with patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=True),
        ):
            assert await async_setup_entry(hass, entry) is True
            await hass.async_block_till_done()

        assert aioclient_mock.call_count == 0
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        assert coordinator.identity_state == coordinator_module.IDENTITY_NO_CONSENT
        flows = hass.config_entries.flow.async_progress()
        assert [flow["context"]["source"] for flow in flows] == [
            config_entries.SOURCE_REAUTH
        ]

        # The test drove async_setup_entry itself, so it owes the unload: the
        # setup armed two time intervals through entry.async_on_unload, and the
        # cleanup check of HA 2024.12 fails on any timer left behind.
        entry.mock_state(hass, ConfigEntryState.LOADED)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.state is ConfigEntryState.NOT_LOADED
