"""Turning what a user types into the POSIX TZ rule the frame stores."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe import timezones
from custom_components.esp32_photoframe.const import DOMAIN
from custom_components.esp32_photoframe.timezones import (
    DATA_TIMEZONE_RULES,
    OPTION_TIMEZONE_NAME,
    TIMEZONES,
    TimezoneRules,
    _first_divergence,
    _rule_only_tzif,
    _tzif_rule,
    async_resolve_timezone,
    async_setup_timezone_rules,
    get_timezone_rules,
    load_timezone_rules,
    posix_rule_from_tzif,
    remember_timezone_name,
    validate_posix_rule,
)

JAN_2026 = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
BERLIN = "CET-1CEST,M3.5.0,M10.5.0/3"


@pytest.mark.parametrize(
    "rule",
    [
        "UTC0",
        "EST5EDT,M3.2.0,M11.1.0",
        BERLIN,
        "<+0530>-5:30",
        "IST-5:30",
        "AAA3BBB,J60/2,J300/2",
        "AAA3BBB,59,300",
        "AAA-14",
        "AAA3BBB,M3.2.0/-167,M11.1.0/167",
    ],
)
def test_valid_posix_rules(rule):
    validate_posix_rule(rule)


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ("X" * 64, "too long"),
        ("UTCé0", "printable ASCII"),
        ("Europe/Nowhere", "Not a known IANA"),
        ("", "Not a known IANA"),
        ("AAA25", "out of range"),
        ("AAA3:60", "out of range"),
        ("AAA3BBB,M13.1.0,M11.1.0", "out of range"),
        ("AAA3BBB,M3.6.0,M11.1.0", "out of range"),
        ("AAA3BBB,M3.2.7,M11.1.0", "out of range"),
        ("AAA3BBB,J0,J300", "out of range"),
        ("AAA3BBB,59,366", "out of range"),
        ("AAA3BBB,M3.2.0/168,M11.1.0", "out of range"),
    ],
)
def test_invalid_posix_rules(rule, message):
    with pytest.raises(ValueError, match=message):
        validate_posix_rule(rule)


@pytest.mark.parametrize(
    ("key", "rule"),
    [
        ("Europe/Berlin", BERLIN),
        ("US/Pacific", "PST8PDT,M3.2.0,M11.1.0"),  # a link, not in the table
        ("UTC", "UTC0"),
    ],
)
def test_rule_from_the_tz_database(key, rule):
    assert posix_rule_from_tzif(key, JAN_2026) == (rule, None)


@pytest.mark.parametrize("key", ["../../etc/passwd", "/etc/localtime", "Mars/Olympus_Mons", ""])
def test_no_rule_for_a_bad_or_unknown_key(key):
    assert posix_rule_from_tzif(key, JAN_2026) is None


def test_tz_database_from_the_tzdata_package(monkeypatch):
    """Without a system tz database (Windows, slim containers) the tzdata package serves."""
    monkeypatch.setattr(timezones.zoneinfo, "TZPATH", ())

    assert posix_rule_from_tzif("Europe/Berlin", JAN_2026) == (BERLIN, None)
    assert posix_rule_from_tzif("Mars/Olympus_Mons", JAN_2026) is None


def test_rule_only_file_reads_back_as_its_rule():
    assert _tzif_rule(_rule_only_tzif(BERLIN), JAN_2026) == (BERLIN, None)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not a tzif file at all, but long enough to hold a header......",
        _rule_only_tzif(BERLIN).replace(b"TZif2", b"TZif\x00", 1),  # version 1: no footer
        _rule_only_tzif(BERLIN)[:-1],  # footer not terminated
        _rule_only_tzif(BERLIN).replace(BERLIN.encode(), b"not-a-rule"),
    ],
)
def test_unusable_tzif_data(data):
    assert _tzif_rule(data, JAN_2026) is None


def test_second_header_must_be_tzif():
    data = bytearray(_rule_only_tzif(BERLIN))
    second = data.index(b"TZif", 4)
    data[second : second + 4] = b"XXXX"

    assert _tzif_rule(bytes(data), JAN_2026) is None


def test_divergence_is_the_first_date_the_rule_gets_wrong():
    # A zone with DST, described by a rule without it: wrong from the spring change
    zone = _rule_only_tzif(BERLIN)

    assert _first_divergence(zone, "CET-1", [], JAN_2026) == "2026-04-01"
    assert _first_divergence(zone, BERLIN, [], JAN_2026) is None


def test_divergence_checked_around_explicit_transitions():
    change = int(datetime(2026, 3, 29, 1, tzinfo=timezone.utc).timestamp())

    assert _first_divergence(_rule_only_tzif(BERLIN), "CET-1", [change], JAN_2026) == "2026-03-29"


def test_load_prefers_the_tz_database_and_sets_diverging_zones_aside():
    def lookup(name, now):
        if name == "Europe/Berlin":
            return ("CET-1", "2027-03-28")  # the database's rule goes wrong
        if name == "Africa/Abidjan":
            return None  # not in this database: the table's rule
        if name == "Europe/Paris":
            return ("CET-1CEST,M3.5.0,M10.5.0/3", None)
        return (TIMEZONES[name], None)

    with patch.object(timezones, "posix_rule_from_tzif", side_effect=lookup):
        rules = load_timezone_rules(JAN_2026)

    assert rules.lookup("europe/berlin") is None
    assert rules.lookup_diverging("Europe/Berlin") == ("Europe/Berlin", "CET-1", "2027-03-28")
    assert rules.lookup("Africa/Abidjan") == ("Africa/Abidjan", "GMT0")
    assert rules.lookup("EUROPE/PARIS") == ("Europe/Paris", BERLIN)


@pytest.mark.parametrize(
    ("rule", "preferred", "name"),
    [
        ("UTC0", [], "Etc/UTC"),  # the zone named for the rule, not Etc/UCT
        ("GMT0", [], "Etc/GMT"),  # not Africa/Abidjan
        (BERLIN, [None, "Europe/Rome"], "Europe/Rome"),
        (BERLIN, ["America/New_York"], "Africa/Ceuta"),  # preferred has another rule
        ("XYZ7", [], None),
    ],
)
def test_name_for_a_stored_rule(rule, preferred, name):
    rules = TimezoneRules(dict(TIMEZONES), {})

    assert rules.name_for_rule(rule, preferred) == name


async def test_table_until_setup_then_the_database(hass):
    assert get_timezone_rules(hass) is timezones._TABLE_RULES

    await async_setup_timezone_rules(hass)
    loaded = get_timezone_rules(hass)
    assert loaded is not timezones._TABLE_RULES

    # Once per session
    await async_setup_timezone_rules(hass)
    assert get_timezone_rules(hass) is loaded


async def test_unreadable_tz_database_falls_back_to_the_table(hass, caplog):
    with patch.object(timezones, "load_timezone_rules", side_effect=OSError("no tzdata")):
        await async_setup_timezone_rules(hass)

    assert get_timezone_rules(hass) is timezones._TABLE_RULES
    assert "Could not read the tz database" in caplog.text


@pytest.mark.parametrize(
    ("value", "resolved"),
    [
        ("Europe/Berlin", ("Europe/Berlin", BERLIN)),
        ("  asia/taipei ", ("Asia/Taipei", "CST-8")),
        ("US/Pacific", (None, "PST8PDT,M3.2.0,M11.1.0")),
        ("EST5EDT,M3.2.0,M11.1.0", (None, "EST5EDT,M3.2.0,M11.1.0")),
        ("JST-9", (None, "JST-9")),
    ],
)
async def test_resolve_time_zone(hass, value, resolved):
    assert await async_resolve_timezone(hass, value) == resolved


@pytest.mark.parametrize(
    ("value", "message"), [("   ", "must not be empty"), ("Nowhere", "Not a known")]
)
async def test_resolve_refuses(hass, value, message):
    with pytest.raises(ValueError, match=message):
        await async_resolve_timezone(hass, value)


async def test_resolve_refuses_a_diverging_zone(hass):
    hass.data[DATA_TIMEZONE_RULES] = TimezoneRules(
        {}, {"America/Havana": ("CST5CDT,M3.2.0/0,M11.1.0/1", "2027-01-01")}
    )

    with pytest.raises(ValueError, match="gets the clock wrong on 2027-01-01"):
        await async_resolve_timezone(hass, "america/havana")


async def test_resolve_refuses_a_diverging_database_key(hass):
    with patch.object(timezones, "posix_rule_from_tzif", return_value=("XYZ3", "2027-05-05")):
        with pytest.raises(ValueError, match="Some/Zone.*2027-05-05"):
            await async_resolve_timezone(hass, "Some/Zone")


async def test_remember_time_zone_name(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={"other": 1})
    entry.add_to_hass(hass)

    remember_timezone_name(hass, entry, "Europe/Berlin")
    assert entry.options == {"other": 1, OPTION_TIMEZONE_NAME: "Europe/Berlin"}

    with patch.object(hass.config_entries, "async_update_entry") as update:
        remember_timezone_name(hass, entry, "Europe/Berlin")
    update.assert_not_called()

    remember_timezone_name(hass, entry, None)
    assert entry.options[OPTION_TIMEZONE_NAME] == ""
