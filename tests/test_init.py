"""Setting a frame up, reloading, unloading and removing it."""

import os

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.esp32_photoframe import async_remove_entry
from custom_components.esp32_photoframe.const import (
    CONF_IMAGE_TOKEN,
    DOMAIN,
    SERVICE_DISPLAY_IMAGE,
    SERVICE_ROTATE,
)
from custom_components.esp32_photoframe.coordinator import (
    cached_image_path,
    frame_authorization,
)

from .conftest import DEVICE_ID


async def test_setup_reads_the_frame_and_registers_everything(hass, config_entry, setup_frame):
    coordinator = setup_frame

    assert config_entry.state is ConfigEntryState.LOADED
    assert coordinator.data["battery"]["battery_level"] == 87
    assert coordinator.data["config"]["rotation_mode"] == "storage"
    # Every frame gets its own image token
    assert len(config_entry.data[CONF_IMAGE_TOKEN]) == 32
    assert hass.services.has_service(DOMAIN, SERVICE_ROTATE)
    assert hass.services.has_service(DOMAIN, SERVICE_DISPLAY_IMAGE)

    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.identifiers == {(DOMAIN, DEVICE_ID)}
    assert device.name == "Frame"
    # The board the frame reports replaces the default make/model
    assert device.manufacturer == "Waveshare"
    assert device.model == "waveshare_photopainter_73"


async def test_unload_stops_the_frame_and_reload_works(hass, config_entry, setup_frame):
    task = setup_frame._availability_check_task

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert config_entry.entry_id not in hass.data[DOMAIN]
    assert task.done()  # the availability loop stopped
    assert hass.states.get("sensor.frame_battery_level").state == "unavailable"

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.frame_battery_level").state == "87"


async def test_setup_while_the_frame_sleeps(hass, frame, config_entry):
    """HA restarting while the frame is in deep sleep still loads the integration."""
    frame.unreachable.add("*")

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    assert config_entry.state is ConfigEntryState.LOADED
    assert coordinator.data["battery"] == {}
    assert not coordinator.available
    assert hass.states.get("sensor.frame_battery_level").state == "unknown"
    assert hass.states.get("button.frame_rotate_image").state == "unavailable"


async def test_cached_config_restores_firmware_gated_entities(hass, frame, config_entry):
    """The config saved last session brings the gated entities back before the frame wakes."""
    frame.unreachable.add("*")
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, "cached_config": {"rotate_cron": ["0 9 *"], "ip_mode": "dhcp"}},
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("text.frame_rotation_schedule").state == "0 9 *"
    assert hass.states.get("select.frame_ip_configuration").state == "dhcp"


async def test_changed_password_applies_without_a_reload(
    hass, aioclient_mock, config_entry, setup_frame
):
    hass.config_entries.async_update_entry(config_entry, options={CONF_PASSWORD: "n3w"})
    await hass.async_block_till_done()
    aioclient_mock.mock_calls.clear()

    await setup_frame.async_refresh()

    assert aioclient_mock.mock_calls
    for method, url, data, headers in aioclient_mock.mock_calls:
        assert headers["Authorization"] == frame_authorization("n3w"), url


async def test_setup_removes_superseded_registry_entries(hass, frame, config_entry):
    registry = er.async_get(hass)
    stale = [
        registry.async_get_or_create("number", DOMAIN, "frame1_rotation_interval"),
        registry.async_get_or_create("number", DOMAIN, "frame1_timezone_offset"),
        registry.async_get_or_create("button", DOMAIN, "frame1_ota_update"),
    ]

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    for entity in stale:
        assert registry.async_get(entity.entity_id) is None


async def test_removing_the_frame_deletes_its_saved_image(hass, config_entry, setup_frame):
    path = cached_image_path(hass, config_entry.entry_id)
    assert os.path.exists(path)  # the first refresh saved the frame's image

    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert not os.path.exists(path)


async def test_removing_a_frame_without_a_saved_image(hass, config_entry):
    # No file: nothing to do, and no error
    await async_remove_entry(hass, config_entry)
    assert not os.path.exists(cached_image_path(hass, config_entry.entry_id))


async def test_removal_survives_an_undeletable_image(hass, config_entry, caplog):
    path = cached_image_path(hass, config_entry.entry_id)
    os.mkdir(path)  # a directory: os.remove fails with an OSError

    await async_remove_entry(hass, config_entry)

    assert "Could not delete" in caplog.text
