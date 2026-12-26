"""
Tests of the cloud data policy (TK-995): nothing continuous, one sign of life.

These tests go through the real SupabaseClient on a fake session (FakeCloud of
test_degraded_mode.py) and the real config entry setup.

Key responsibilities:
- Sign of life: at most one PATCH per local calendar day and per installation,
  carrying the day without the hour, reserved in the local store before it
  leaves, never sent twice even when its answer is lost
- Presence, activity and light level: never sent by a timer, a sync, an outage
  or a recovery; only within the payload of a manual action
- Static guard: the closed list of the client's methods that reach the network
  (WRITE_METHODS), each with its class, its callers and a sample call whose
  traffic is judged by the same function as the scenarios
"""

import ast
import inspect
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from ..const import CONF_CONTRACT_ACCEPTED, DOMAIN
from ..utils import supabase_client as supabase_client_module
from . import test_consent_categories as consent_tests
from . import test_degraded_mode as dm

degraded_hass = dm.degraded_hass
fake_cloud = dm.fake_cloud
assert_no_unexpected_errors = dm.assert_no_unexpected_errors
cloud = consent_tests.cloud
unload_after = consent_tests.unload_after

PACKAGE_DIR = Path(supabase_client_module.__file__).resolve().parents[1]
CLIENT_MODULE = "utils/supabase_client.py"
STORE_KEY = "linus_brain.instance"
PARIS = "Europe/Paris"
MORNING = "2026-12-24T07:00:00+00:00"
DAY = "2026-12-24"
NEXT_MORNING = "2026-12-25T07:00:00+00:00"
NEXT_DAY = "2026-12-25"

LAST_SEEN_FAILURES = ["timeout", "http_503", "applied_then_timeout"]


# ---------------------------------------------------------------------------
# The single judge of the traffic
# ---------------------------------------------------------------------------

SENSOR_KEYS = {
    "presence_detected",
    "illuminance",
    "activity",
    "activity_duration",
    "sun_elevation",
}


def _keys(value: Any) -> Iterator[str]:
    """Every key of a JSON value, nested ones included."""
    if isinstance(value, dict):
        for key, nested in value.items():
            yield str(key)
            yield from _keys(nested)
    elif isinstance(value, list | tuple):
        for nested in value:
            yield from _keys(nested)


def _sensor_sends(journal: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Return the requests that carry a presence, activity or light level value.

    The one exception is the payload of a manual action: a POST on
    light_actions marked is_manual. Every test of this module, the negative
    cases and the guard on WRITE_METHODS go through this function.
    """
    offenders = []
    for call in journal:
        keys = {*_keys(call["body"]), *_keys(call["params"])}
        if not any(key in SENSOR_KEYS or "lux" in key.lower() for key in keys):
            continue
        body = call["body"]
        if (
            call["verb"] == "POST"
            and call["path"] == "light_actions"
            and isinstance(body, dict)
            and body.get("is_manual") is True
        ):
            continue
        offenders.append(call)
    return offenders


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _signs_of_life(cloud: dm.FakeCloud) -> list[Any]:
    """Bodies of the PATCH on ha_instances that left, answered or not."""
    return [
        call["body"]
        for call in cloud.journal
        if call["verb"] == "PATCH" and call["path"] == "ha_instances"
    ]


async def _go_to(hass: HomeAssistant, freezer: Any, moment: str) -> None:
    """Move the frozen clock to a UTC moment and fire the due timers."""
    freezer.move_to(moment)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


async def _start(
    hass: HomeAssistant,
    cloud: dm.FakeCloud,
    freezer: Any,
    moment: str = MORNING,
    zone: str = PARIS,
) -> MockConfigEntry:
    """Start Linus Brain for the first time, at a moment and in a time zone."""
    await hass.config.async_set_time_zone(zone)
    freezer.move_to(moment)
    entry = dm._register_entry(hass)
    await consent_tests._setup(hass, entry, cloud)
    return entry


async def _stop(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Unload the entry, as a Home Assistant restart does."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def _restart(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: dm.FakeCloud
) -> None:
    """Restart Linus Brain: its memory is lost, only the store remains."""
    await _stop(hass, entry)
    await consent_tests._setup(hass, entry, cloud)


async def _sync_now(hass: HomeAssistant) -> None:
    """Call the linus_brain.sync_now service."""
    await hass.services.async_call(DOMAIN, "sync_now", {}, blocking=True)
    await hass.async_block_till_done()


async def _manual(hass: HomeAssistant, state: str) -> None:
    """Make a user switch the light."""
    await dm._manual_light_action(hass, None, state)


# ---------------------------------------------------------------------------
# Sign of life
# ---------------------------------------------------------------------------


class TestDailySignOfLife:
    """At most one sign of life per local day and per installation."""

    async def test_one_per_local_day_whatever_happens(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        """Every occasion of a day shares one request; the next day has its own."""
        hass = degraded_hass
        entry = await _start(hass, cloud, freezer)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

        for state in ("on", "off", "on"):
            await _manual(hass, state)
        await _sync_now(hass)
        await _sync_now(hass)

        # Outage seen by the probe, then recovery (three identity passes)
        cloud.mode = "timeout"
        await dm._advance(hass, freezer, dm.RECOVERY_PROBE_INTERVAL)
        await _manual(hass, "off")
        cloud.mode = "ok"
        await dm._advance_until(
            hass, freezer, lambda: len(cloud.received_light_actions) == 4
        )

        # Restart, then a restart that has to reclaim the instance
        await _restart(hass, entry, cloud)
        cloud.identity = "unknown_instance"
        mark = len(cloud.journal)
        await _restart(hass, entry, cloud)
        paths = [call["path"] for call in cloud.journal[mark:]]
        assert "rpc/reclaim_instance" in paths
        cloud.identity = "ok"

        # 23:55 in Paris: still the same day
        await _go_to(hass, freezer, "2026-12-24T22:55:00+00:00")
        await _sync_now(hass)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

        # 00:05 in Paris, still the 24th in UTC: a new local day
        await _go_to(hass, freezer, "2026-12-24T23:05:00+00:00")
        await _sync_now(hass)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}, {"last_seen": NEXT_DAY}]

        # The UTC day changes, the local one does not
        await _go_to(hass, freezer, "2026-12-25T00:30:00+00:00")
        await _sync_now(hass)
        assert len(_signs_of_life(cloud)) == 2
        assert_no_unexpected_errors()

    async def test_the_day_is_stored_before_the_request_leaves(
        self, degraded_hass, cloud, freezer, unload_after, hass_storage, monkeypatch
    ):
        """The client gets the day alone, once the store already holds it."""
        client_class = dm._integration_module("utils.supabase_client").SupabaseClient
        seen: list[tuple[Any, Any]] = []
        original = client_class.update_instance_last_seen

        async def _spy(self, instance_id, day):
            seen.append((day, hass_storage[STORE_KEY]["data"].get("last_seen_day")))
            return await original(self, instance_id, day)

        monkeypatch.setattr(client_class, "update_instance_last_seen", _spy)
        await _start(degraded_hass, cloud, freezer)

        assert seen == [(date(2026, 12, 24), DAY)]
        assert type(seen[0][0]) is date
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

    @pytest.mark.parametrize("failure", LAST_SEEN_FAILURES)
    async def test_a_failed_one_is_not_sent_again_the_same_day(
        self,
        degraded_hass,
        cloud,
        freezer,
        unload_after,
        assert_no_unexpected_errors,
        failure,
    ):
        """A lost answer cannot be told from a lost request: never a second one."""
        hass = degraded_hass
        cloud.last_seen_failure = failure
        entry = await _start(hass, cloud, freezer)
        assert len(_signs_of_life(cloud)) == 1

        cloud.last_seen_failure = None
        await _manual(hass, "on")
        await _sync_now(hass)
        await _restart(hass, entry, cloud)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

        await _go_to(hass, freezer, NEXT_MORNING)
        await _sync_now(hass)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}, {"last_seen": NEXT_DAY}]
        assert_no_unexpected_errors()

    async def test_nothing_leaves_when_the_day_cannot_be_stored(
        self, degraded_hass, cloud, freezer, unload_after, monkeypatch, caplog
    ):
        """No reservation, no request; the next occasion of the day retries."""
        hass = degraded_hass
        original = Store._async_write_data

        async def _disk_full(self, data):
            # Home Assistant's Store logs this error and does not raise it
            if self.key == STORE_KEY:
                raise WriteError("disk full")
            await original(self, data)

        with monkeypatch.context() as patched:
            patched.setattr(Store, "_async_write_data", _disk_full)
            entry = await _start(hass, cloud, freezer)
            await _sync_now(hass)
        assert _signs_of_life(cloud) == []
        assert "Sign of life not sent" in caplog.text

        await _restart(hass, entry, cloud)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

    async def test_an_unconfirmed_instance_does_not_burn_the_day(
        self, degraded_hass, cloud, freezer, unload_after, hass_storage
    ):
        """Restarted during an outage: the day is kept for the recovery."""
        hass = degraded_hass
        entry = await _start(hass, cloud, freezer)
        await _stop(hass, entry)
        await _go_to(hass, freezer, NEXT_MORNING)

        cloud.mode = "http_503"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # the probe sees the outage: its end will start a recovery
        await dm._advance(hass, freezer, dm.RECOVERY_PROBE_INTERVAL)
        assert hass_storage[STORE_KEY]["data"]["last_seen_day"] == DAY
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

        cloud.mode = "ok"
        await dm._advance_until(
            hass, freezer, lambda: len(_signs_of_life(cloud)) == 2, max_ticks=5
        )
        assert _signs_of_life(cloud)[1] == {"last_seen": NEXT_DAY}

    @pytest.mark.parametrize(
        ("before", "day", "after", "next_day"),
        [
            # 00:30 and 23:30 the day the clocks go forward (23 h long)
            ("2027-03-27T23:30", "2027-03-28", "2027-03-28T21:30", None),
            # 00:30 and 23:30 the day the clocks go back (25 h long)
            ("2027-10-30T22:30", "2027-10-31", "2027-10-31T22:30", None),
            # 23:30 that day, then 00:30 the next one
            ("2027-03-28T21:30", "2027-03-28", "2027-03-28T22:30", "2027-03-29"),
            ("2027-10-31T22:30", "2027-10-31", "2027-10-31T23:30", "2027-11-01"),
        ],
        ids=["spring_same", "autumn_same", "spring_next", "autumn_next"],
    )
    async def test_clock_changes(
        self,
        degraded_hass,
        cloud,
        freezer,
        unload_after,
        before,
        day,
        after,
        next_day,
    ):
        """The day is the calendar one, not 24 hours."""
        await _start(degraded_hass, cloud, freezer, f"{before}:00+00:00")
        await _go_to(degraded_hass, freezer, f"{after}:00+00:00")
        await _sync_now(degraded_hass)

        expected = [day] if next_day is None else [day, next_day]
        assert _signs_of_life(cloud) == [{"last_seen": d} for d in expected]

    async def test_a_time_zone_that_brings_the_day_back_sends_nothing(
        self, degraded_hass, cloud, freezer, unload_after
    ):
        """Kiritimati (UTC+14) then Honolulu (UTC-10): the date goes back."""
        hass = degraded_hass
        moment = "2026-12-24T12:00:00+00:00"
        await _start(hass, cloud, freezer, moment, "Pacific/Kiritimati")
        assert _signs_of_life(cloud) == [{"last_seen": NEXT_DAY}]

        await hass.config.async_set_time_zone("Pacific/Honolulu")
        await _sync_now(hass)
        await _go_to(hass, freezer, "2026-12-25T12:00:00+00:00")
        await _sync_now(hass)

        assert _signs_of_life(cloud) == [{"last_seen": NEXT_DAY}]

    async def test_a_clock_once_far_ahead_does_not_stop_it(
        self, degraded_hass, cloud, freezer, unload_after, caplog
    ):
        """Started in 2036, then the clock is right again: one per day resumes."""
        hass = degraded_hass
        entry = await _start(hass, cloud, freezer, "2036-02-07T07:00:00+00:00")
        assert _signs_of_life(cloud) == [{"last_seen": "2036-02-07"}]
        cloud.journal.clear()
        caplog.clear()

        await _go_to(hass, freezer, MORNING)
        await _restart(hass, entry, cloud)
        await _sync_now(hass)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]
        assert caplog.text.count("Stored day of the last sign of life ignored") == 1

        await _go_to(hass, freezer, "2026-12-25T07:00:00+00:00")
        await _sync_now(hass)
        assert _signs_of_life(cloud) == [{"last_seen": DAY}, {"last_seen": NEXT_DAY}]

    @pytest.mark.parametrize(
        ("stored", "sent"),
        [
            ("2026-12-24", False),
            ("2026-12-26", False),
            ("2026-12-27", True),
            ("tomorrow", True),
            (20261224, True),
        ],
    )
    async def test_the_stored_day_counts_up_to_two_days_ahead(
        self, degraded_hass, cloud, freezer, unload_after, hass_storage, stored, sent
    ):
        """Two time zones are at most 26 hours apart; anything else is ignored."""
        hass = degraded_hass
        entry = await _start(hass, cloud, freezer)
        cloud.journal.clear()
        await _stop(hass, entry)
        hass_storage[STORE_KEY]["data"]["last_seen_day"] = stored

        await consent_tests._setup(hass, entry, cloud)

        assert _signs_of_life(cloud) == ([{"last_seen": DAY}] if sent else [])

    async def test_registering_again_the_same_day_sends_no_second_one(
        self, degraded_hass, cloud, freezer, unload_after
    ):
        """The row was deleted: a new instance, the same installation and day."""
        entry = await _start(degraded_hass, cloud, freezer)
        cloud.identity = "row_deleted"
        await _restart(degraded_hass, entry, cloud)

        coordinator = dm._entry_data(degraded_hass, entry)["coordinator"]
        assert coordinator.instance_id == dm.NEW_INSTANCE_ID
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]

    async def test_a_second_entry_sends_no_second_one(
        self, degraded_hass, cloud, freezer, unload_after
    ):
        """An old duplicate entry of the same installation adds nothing."""
        hass = degraded_hass
        await _start(hass, cloud, freezer)
        duplicate = MockConfigEntry(
            domain=DOMAIN, version=1, data={CONF_CONTRACT_ACCEPTED: True}
        )
        duplicate.add_to_hass(hass)
        await hass.config_entries.async_setup(duplicate.entry_id)
        await hass.async_block_till_done()

        assert duplicate.state is not ConfigEntryState.LOADED
        assert _signs_of_life(cloud) == [{"last_seen": DAY}]


# ---------------------------------------------------------------------------
# Presence, activity and light level
# ---------------------------------------------------------------------------

# Everything a home may POST or PATCH, besides reads sent as a POST
ALLOWED_WRITES = {
    ("POST", "/auth/v1/signup"),
    ("POST", "/auth/v1/token"),
    ("POST", "rpc/register_instance"),
    ("POST", "rpc/reclaim_instance"),
    ("POST", "rpc/get_latest_app_version"),
    ("POST", "light_actions"),
    ("PATCH", "ha_instances"),
}


def _writes(cloud: dm.FakeCloud) -> set[tuple[str, str]]:
    """Verb and path of every POST / PATCH that left."""
    return {
        (call["verb"], call["path"]) for call in cloud.journal if call["verb"] != "GET"
    }


async def _live(hass: HomeAssistant, freezer: Any, minutes: int) -> None:
    """Let someone move around: motion and light level change every 5 minutes."""
    for step in range(minutes // 5):
        hass.states.async_set(
            dm.MOTION_ID, "off" if step % 2 else "on", {"device_class": "motion"}
        )
        hass.states.async_set(
            dm.LUX_ID,
            str(3 + step),
            {"device_class": "illuminance", "unit_of_measurement": "lx"},
        )
        await dm._advance(hass, freezer, 300)


class TestNoContinuousSensorData:
    """Three hours of life in the home send no presence nor light level."""

    async def test_three_hours_of_life_and_one_manual_action(
        self, degraded_hass, cloud, freezer, unload_after, assert_no_unexpected_errors
    ):
        """Sensors, automatic lighting, syncs: only the manual action leaves."""
        hass = degraded_hass
        await _start(hass, cloud, freezer)
        turn_on = async_mock_service(hass, "light", "turn_on")
        async_mock_service(hass, "light", "turn_off")
        await dm._turn_feature(hass, True)

        await _live(hass, freezer, 60)
        assert turn_on, "the automatic lighting never ran: the scenario is empty"
        # The light follows the automation: no user behind it
        hass.states.async_set(dm.LIGHT_ID, "on", context=Context())
        await hass.async_block_till_done()
        await _sync_now(hass)
        await hass.services.async_call(
            "button",
            "press",
            {
                "entity_id": dm.er.async_get(hass).async_get_entity_id(
                    "button", DOMAIN, dm.SYNC_BUTTON_UNIQUE_ID
                )
            },
            blocking=True,
        )
        await _live(hass, freezer, 60)
        assert cloud.received_light_actions == []

        await _manual(hass, "off")
        await _live(hass, freezer, 60)

        assert _sensor_sends(cloud.journal) == []
        assert _writes(cloud) <= ALLOWED_WRITES
        assert len(cloud.received_light_actions) == 1
        assert consent_tests._calls(cloud, "POST", "light_actions") == 1
        # The exception is not empty: the manual action does carry the context
        assert "illuminance" in cloud.received_light_actions[0]
        assert_no_unexpected_errors()

    @pytest.mark.parametrize("failure_mode", dm.FAILURE_MODES)
    async def test_an_outage_and_its_recovery_replay_only_the_manual_action(
        self,
        degraded_hass,
        cloud,
        freezer,
        unload_after,
        assert_no_unexpected_errors,
        failure_mode,
    ):
        """What the sensors saw during the outage is not caught up afterwards."""
        hass = degraded_hass
        await _start(hass, cloud, freezer)
        cloud.mode = failure_mode
        await _live(hass, freezer, 30)
        await _manual(hass, "on")
        await _live(hass, freezer, 30)
        assert cloud.received_light_actions == []

        cloud.mode = "ok"
        await _live(hass, freezer, 60)

        assert len(cloud.received_light_actions) == 1
        assert _sensor_sends(cloud.journal) == []
        assert _writes(cloud) <= ALLOWED_WRITES
        assert_no_unexpected_errors()


# ---------------------------------------------------------------------------
# Static guard: every method that reaches the network is classified
# ---------------------------------------------------------------------------


class Route(NamedTuple):
    """A method of SupabaseClient that reaches the network."""

    kind: str
    callers: frozenset[str]
    args: tuple[Any, ...] = ()


COORDINATOR = frozenset({"coordinator.py"})
CLIENT = frozenset({CLIENT_MODULE})
UNUSED: frozenset[str] = frozenset()
URL = "https://demo.supabase.co/rest/v1/"
MANUAL_ACTION = {
    "entity_id": dm.LIGHT_ID,
    "is_manual": True,
    "presence_detected": True,
    "illuminance": 12.0,
}

# kind: identity, session (auth of this home), read, sign_of_life (once a
# day), manual_action (the only one allowed to carry a sensor value), helper
# (transport, private to the client), refused (outside the consent registry,
# never leaves in production). A new method that reaches _send or
# _auth_request must be added here in the same PR (rule L2).
WRITE_METHODS: dict[str, Route] = {
    "async_signup": Route("session", COORDINATOR),
    "_async_refresh_locked": Route("session", CLIENT),
    "async_refresh_session": Route("session", CLIENT),
    "_async_access_token": Route("session", CLIENT),
    "_http_get": Route("helper", CLIENT, (f"{URL}area_insights",)),
    "_http_post": Route("helper", CLIENT, (f"{URL}rpc/x", {})),
    "_http_patch": Route("helper", CLIENT, (f"{URL}ha_instances", {})),
    "_identity_rpc": Route("helper", CLIENT, (f"{URL}rpc/register_instance", {})),
    "register_instance": Route("identity", COORDINATOR, (dm.HA_UUID, "Home")),
    "reclaim_instance": Route("identity", COORDINATOR, (dm.HA_UUID, "secret-x")),
    "instance_is_owned": Route("identity", COORDINATOR, (dm.INSTANCE_ID,)),
    "async_ping": Route("read", frozenset({"utils/cloud_recovery.py"})),
    "fetch_rules": Route("read", COORDINATOR),
    "fetch_rules_for_instance": Route("read", COORDINATOR, (dm.INSTANCE_ID,)),
    "get_rule_for_area": Route(
        "read", frozenset({"services.py"}), (dm.INSTANCE_ID, dm.AREA_ID)
    ),
    "fetch_activity_types": Route("read", frozenset({"utils/app_storage.py"})),
    "fetch_app_with_actions": Route(
        "read", frozenset({"utils/app_storage.py"}), ("automatic_lighting",)
    ),
    "fetch_area_insights": Route(
        "read", frozenset({"utils/insights_manager.py"}), (dm.INSTANCE_ID,)
    ),
    "fetch_learned_turn_on_brightness": Route(
        "read", frozenset({"utils/learned_brightness.py"})
    ),
    "update_instance_last_seen": Route(
        "sign_of_life", COORDINATOR, (dm.INSTANCE_ID, date(2026, 12, 24))
    ),
    "send_light_action": Route(
        "manual_action", frozenset({"utils/light_learning.py"}), (MANUAL_ACTION,)
    ),
    "push_rules_for_instance": Route(
        "refused",
        UNUSED,
        (
            dm.INSTANCE_ID,
            [{"area_id": dm.AREA_ID, "activity_rules": {"empty": {"actions": []}}}],
        ),
    ),
}

# Strings equal to a method's name that name something else: the service
# linus_brain.fetch_rules
HOMONYMS = {("services.py", "fetch_rules")}

TRANSPORT = {"_send", "_auth_request"}
HTTP_MODULES = {
    "aiohttp",
    "http",
    "httpx",
    "requests",
    "socket",
    "urllib",
    "websockets",
}
HTTP_NAMES = {
    "async_get_clientsession",
    "async_create_clientsession",
    "get_async_client",
}


def _self_reads(method: ast.AST) -> set[str]:
    """Attributes of self read by a method; a computed name is reported as such."""
    names = set()
    for node in ast.walk(method):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        ):
            names.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "self"
        ):
            target = node.args[1]
            names.add(
                str(target.value) if isinstance(target, ast.Constant) else "_send"
            )
    return names


def _writers(source: str) -> set[str]:
    """
    Methods of SupabaseClient that reach _send or _auth_request, at any depth.

    Fixed point over the attributes of self each method reads, so a wrapper of
    a wrapper is found too. A getattr(self, <computed name>) counts as reaching
    the network: it cannot be proved harmless.
    """
    client = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "SupabaseClient"
    )
    reads = {
        node.name: _self_reads(node)
        for node in client.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    reached = set(TRANSPORT)
    while True:
        found = {name for name, read in reads.items() if read & reached} | reached
        if found == reached:
            return reached - TRANSPORT
        reached = found


def _production_sources() -> dict[str, str]:
    """Source of every module of the integration, tests excluded."""
    return {
        relative: path.read_text(encoding="utf-8")
        for path in sorted(PACKAGE_DIR.rglob("*.py"))
        if not (relative := path.relative_to(PACKAGE_DIR).as_posix()).startswith(
            "tests/"
        )
    }


def _callers(sources: dict[str, str]) -> dict[str, set[str]]:
    """Modules that name each method of WRITE_METHODS, as an attribute or a string."""
    callers: dict[str, set[str]] = {name: set() for name in WRITE_METHODS}
    for module, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute):
                name = node.attr
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and (module, node.value) not in HOMONYMS
            ):
                name = node.value
            else:
                continue
            if name in callers:
                callers[name].add(module)
    return callers


def _http_openers(sources: dict[str, str]) -> set[str]:
    """Modules that import an HTTP library or ask Home Assistant for a session."""
    openers = set()
    for module, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                if node.level == 0:
                    names.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Attribute):
                names = {node.attr} & HTTP_NAMES
            else:
                continue
            if names & (HTTP_MODULES | HTTP_NAMES):
                openers.add(module)
    return openers


@pytest.fixture
def sample_client(degraded_hass: HomeAssistant, cloud: dm.FakeCloud) -> Any:
    """The real client, on the fake cloud, with every category accepted."""
    module = dm._integration_module("utils.supabase_client")
    client = module.SupabaseClient(degraded_hass, category_allowed=lambda _: True)
    client.restore_session(
        {
            "access_token": "access-0",
            "refresh_token": "refresh-0",
            "expires_at": dt_util.utcnow().timestamp() + 3600,
            "user_id": "anon-user",
        }
    )
    return client


async def _sample_traffic(
    client: Any, cloud: dm.FakeCloud, method: str
) -> list[dict[str, Any]]:
    """Run the sample call of a method; return the requests it sent."""
    if method == "_async_access_token":
        # Only reaches the network to renew a session about to expire
        client._session["expires_at"] = dt_util.utcnow().timestamp() + 1
    cloud.journal.clear()
    await getattr(client, method)(*WRITE_METHODS[method].args)
    return cloud.journal


class TestNetworkMethodsGuard:
    """No method reaches the network without a class, callers and a sample."""

    def test_the_list_is_closed(self):
        source = inspect.getsource(supabase_client_module)

        assert _writers(source) == set(WRITE_METHODS)

    @pytest.mark.parametrize(
        "body",
        [
            "await self._http_post('x', data)",
            "await self.send_light_action(data)",
            "send = self._http_patch\n        await send('x', data)",
            "await getattr(self, name)(data)",
            "await getattr(self, '_send')('post', data)",
        ],
        ids=["helper", "wrapper", "alias", "computed_name", "constant_name"],
    )
    def test_a_new_method_is_found(self, body):
        """Negative case: an added route is seen by the same function."""
        source = inspect.getsource(supabase_client_module)
        added = f"\n    async def send_presence(self, name, data):\n        {body}\n"
        # the client is the last class of its module
        assert _writers(source.rstrip() + "\n" + added) == {
            *WRITE_METHODS,
            "send_presence",
        }

    @pytest.mark.parametrize("method", WRITE_METHODS)
    async def test_each_sample_leaves_without_sensor_data(
        self, sample_client, cloud, method
    ):
        traffic = await _sample_traffic(sample_client, cloud, method)

        assert traffic, f"the sample call of {method} sends nothing: it proves nothing"
        assert _sensor_sends(traffic) == []
        if WRITE_METHODS[method].kind == "read":
            assert all(
                call["verb"] == "GET" or call["path"] == "rpc/get_latest_app_version"
                for call in traffic
            )

    async def test_the_sign_of_life_carries_the_day_only(self, sample_client, cloud):
        traffic = await _sample_traffic(
            sample_client, cloud, "update_instance_last_seen"
        )

        assert [call["body"] for call in traffic] == [{"last_seen": DAY}]

    @pytest.mark.parametrize(
        "extra",
        [
            {"illuminance": 12.0},
            {"presence_detected": False},
            {"context": [{"activity": "movement"}]},
            {"salon_lux": 3},
        ],
        ids=["illuminance", "presence", "nested", "lux"],
    )
    async def test_a_sign_of_life_with_sensor_data_is_caught(
        self, sample_client, cloud, monkeypatch, extra
    ):
        """Negative case: the forbidden send, through the real client."""

        async def _leaky(self, instance_id, day):
            payload = {"last_seen": day.isoformat(), **extra}
            await self._http_patch(f"{self.rest_url}/ha_instances", payload)

        monkeypatch.setattr(type(sample_client), "update_instance_last_seen", _leaky)
        traffic = await _sample_traffic(
            sample_client, cloud, "update_instance_last_seen"
        )

        assert _sensor_sends(traffic) == traffic
        assert len(traffic) == 1

    @pytest.mark.parametrize("is_manual", [False, None, "yes"])
    async def test_a_light_action_not_manual_is_caught(
        self, sample_client, cloud, is_manual
    ):
        """Negative case: the exception covers a manual action only."""
        cloud.journal.clear()
        await sample_client.send_light_action({**MANUAL_ACTION, "is_manual": is_manual})

        assert len(_sensor_sends(cloud.journal)) == 1

    def test_each_method_is_called_from_its_allowed_modules_only(self):
        callers = _callers(_production_sources())

        assert callers == {
            name: set(route.callers) for name, route in WRITE_METHODS.items()
        }

    def test_an_unexpected_caller_is_found(self):
        """Negative case, by the same function: a timer sending light actions."""
        sources = _production_sources()
        sources["utils/area_manager.py"] += (
            "\nasync def tick(client, data):\n"
            "    await client.send_light_action(data)\n"
            "    await getattr(client, 'update_instance_last_seen')(data)\n"
        )
        callers = _callers(sources)

        assert "utils/area_manager.py" in callers["send_light_action"]
        assert "utils/area_manager.py" in callers["update_instance_last_seen"]

    def test_only_the_client_opens_an_http_session(self):
        assert _http_openers(_production_sources()) == {CLIENT_MODULE}

    @pytest.mark.parametrize(
        "source",
        [
            "import aiohttp",
            "import urllib.request",
            "from aiohttp import ClientSession",
            "from homeassistant.helpers.aiohttp_client import async_get_clientsession",
            "def f(helper, hass):\n    return helper.async_get_clientsession(hass)",
        ],
    )
    def test_another_http_session_is_found(self, source):
        """Negative case, by the same function."""
        assert _http_openers({"utils/x.py": source}) == {"utils/x.py"}
