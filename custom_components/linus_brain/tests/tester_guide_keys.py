"""
Keys the tester guides cite, shared by the release and the integration tests (TK-985).

GUIDE-TESTEUR.md and TESTER-GUIDE.md name entities and options by their
translation_key, in backticks. This module is the single list of those keys.

Key responsibilities:
- tests/release/test_public_texts.py loads it by file path, with only pytest
  installed: each guide must cite every key, cite no other one, and each key
  must exist in the exported en.json and fr.json
- test_tester_guide_entities.py imports it and proves each key on the real
  integration (entity registry, options flow, consent form, state attributes)

Pure data: no Home Assistant import, no import of the integration package, so
that loading it by path never runs the component's __init__.py.
"""

# translation_key of the entities the guides cite, by platform
ENTITY_KEYS: dict[str, tuple[str, ...]] = {
    "switch": ("feature_automatic_lighting",),
    "number": ("turn_on_brightness",),
    "sensor": ("activity", "cloud_health", "dark_threshold", "last_sync", "errors"),
}

# Fields of the options flow `init` step the guides cite
OPTION_KEYS: tuple[str, ...] = ("use_sun_elevation", "dark_lux_threshold")

# Fields of the config flow `consent` step the guides cite
CONSENT_KEYS: tuple[str, ...] = ("accept_contract",)

# State attributes the guides cite in backticks, each with the translation_key
# of the sensor that carries it. A written list, never a prefix filter.
STATE_ATTRIBUTES: dict[str, str] = {"instance_id": "cloud_health"}


def cited_keys() -> frozenset[str]:
    """Every key a guide cites in backticks: each one must appear in each guide."""
    return frozenset(
        [key for keys in ENTITY_KEYS.values() for key in keys]
        + list(OPTION_KEYS)
        + list(CONSENT_KEYS)
        + list(STATE_ATTRIBUTES)
    )
