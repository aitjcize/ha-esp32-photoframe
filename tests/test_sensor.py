"""Sensors show what the frame reports, and keep it while the frame sleeps."""

from datetime import datetime, timedelta

import pytest
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from custom_components.esp32_photoframe.const import API_BATTERY


@pytest.mark.parametrize(
    ("entity_id", "state"),
    [
        ("sensor.frame_battery_level", "87"),
        ("sensor.frame_battery_voltage", "4.012"),  # mV from the frame, V in HA
        ("sensor.frame_charging", "on"),
        ("sensor.frame_usb_connected", "on"),
        ("sensor.frame_battery_connected", "on"),
        ("sensor.frame_current_version", "v2.20.1"),
        ("sensor.frame_latest_version", "v2.21.0"),
        ("sensor.frame_ota_state", "update_available"),
        ("sensor.frame_online", "on"),
        ("sensor.frame_temperature", "21.5"),
        ("sensor.frame_humidity", "40.2"),
    ],
)
async def test_sensor_values_from_the_frame(
    hass, enable_all_entities, setup_frame, entity_id, state
):
    assert hass.states.get(entity_id).state == state


async def test_version_sensors_are_disabled_by_default(hass, setup_frame):
    for entity_id in (
        "sensor.frame_current_version",
        "sensor.frame_latest_version",
        "sensor.frame_ota_state",
    ):
        assert hass.states.get(entity_id) is None


async def test_battery_flags_follow_the_frame(hass, frame, setup_frame):
    frame.battery.update(charging=False, usb_connected=False, battery_voltage=3650)

    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_charging").state == "off"
    assert hass.states.get("sensor.frame_usb_connected").state == "off"
    assert hass.states.get("sensor.frame_battery_voltage").state == "3.65"


async def test_frame_without_a_climate_sensor(hass, frame, setup_frame):
    frame.sensor = {"status": "not_available"}

    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert setup_frame.data["sensor"] == {"available": False}
    assert hass.states.get("sensor.frame_temperature").state == "unknown"
    assert hass.states.get("sensor.frame_humidity").state == "unknown"


async def test_values_survive_the_frame_falling_asleep(hass, frame, notify):
    await notify("offline")
    frame.unreachable.add("*")

    await hass.data["esp32_photoframe"]["frame1"].async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_online").state == "off"
    assert hass.states.get("sensor.frame_battery_level").state == "87"
    assert hass.states.get("sensor.frame_temperature").state == "21.5"


async def test_battery_endpoint_error_keeps_the_last_reading(hass, frame, setup_frame):
    frame.battery["battery_level"] = 50
    frame.status[("get", API_BATTERY)] = 500

    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_battery_level").state == "87"


async def test_online_falls_back_to_the_last_update_time(hass, frame, setup_frame):
    """A failed poll leaves the frame online for two minutes after it was last heard."""
    setup_frame.last_update_success = False
    setup_frame.async_update_listeners()
    assert hass.states.get("sensor.frame_online").state == "on"

    setup_frame._last_update_time = datetime.now() - timedelta(minutes=3)
    setup_frame.async_update_listeners()
    assert hass.states.get("sensor.frame_online").state == "off"

    setup_frame._last_update_time = None
    setup_frame.async_update_listeners()
    assert hass.states.get("sensor.frame_online").state == "off"


async def test_battery_level_restored_after_a_restart(hass, frame, config_entry):
    """With the frame asleep at startup, the battery shows its last level, not unknown."""
    frame.unreachable.add("*")
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("sensor.frame_battery_level", "64"),
                {"native_value": 64, "native_unit_of_measurement": "%"},
            )
        ],
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_battery_level").state == "64"


async def test_fresh_battery_reading_wins_over_the_restored_one(hass, frame, config_entry):
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("sensor.frame_battery_level", "64"),
                {"native_value": 64, "native_unit_of_measurement": "%"},
            )
        ],
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_battery_level").state == "87"
