"""A firmware install asked for while the frame sleeps waits for its next wake.

Installing from the update entity used to fail outright on a deep-sleeping
frame. Now Home Assistant keeps the request, and its reply to the frame's next
online notification carries ``install_update: true``; the frame then installs
during that wake. Firmware that predates this (no ``auto_update`` in its
config) ignores the reply, so it keeps getting an error instead.
"""

import asyncio
from datetime import datetime
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import (
    API_BATTERY,
    API_CONFIG,
    API_CURRENT_IMAGE,
    API_OTA_STATUS,
    API_PROCESSING_SETTINGS,
    API_SENSOR,
    API_SYSTEM_INFO,
    CONF_HOST,
    DOMAIN,
)
from custom_components.esp32_photoframe.coordinator import PhotoFrameCoordinator
from custom_components.esp32_photoframe.update import PhotoFrameFirmwareUpdate
from custom_components.esp32_photoframe.view import PhotoFrameNotifyView

FRAME = "http://192.168.1.50"
DEVICE_ID = "aabbccddeeff"


@pytest.fixture
def entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        # The test client posts notifications from 127.0.0.1: the address
        # the frame answered from, as far as the integration knows
        data={
            CONF_HOST: FRAME,
            "device_id": DEVICE_ID,
            "frame_addresses": {"reported": ["127.0.0.1"]},
        },
        entry_id="frame1",
    )
    entry.add_to_hass(hass)
    return entry


def _coordinator(hass, entry, config, asleep=True):
    coordinator = PhotoFrameCoordinator(hass, entry)
    coordinator._device_online = not asleep  # it said it was going to sleep
    coordinator._last_config_data = dict(config)
    coordinator.data = {
        "config": dict(config),
        "ota": {
            "current_version": "v2.20.1",
            "latest_version": "v2.21.0",
            "state": "update_available",
        },
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return coordinator


def _entity(hass, entry, coordinator):
    entity = PhotoFrameFirmwareUpdate(coordinator, entry)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    # As if added to Home Assistant: hear the coordinator's updates
    coordinator.async_add_listener(entity._handle_coordinator_update)
    return entity


async def _follow_forever():
    """Stands in for _async_track_install: the install is still running."""
    await asyncio.Event().wait()


@pytest.fixture
async def notify(hass, hass_client_no_auth):
    """Post a notification as the frame would, and return HA's reply."""
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(PhotoFrameNotifyView(hass))
    client = await hass_client_no_auth()

    async def post(state):
        response = await client.post(
            "/api/esp32_photoframe/notify",
            json={"device_id": DEVICE_ID, "device_name": "Frame", "state": state},
        )
        assert response.status == 200
        return await response.json()

    return post


async def test_install_on_a_sleeping_frame_waits_for_its_wake(hass, aioclient_mock, entry, notify):
    coordinator = _coordinator(hass, entry, {"auto_update": False})
    entity = _entity(hass, entry, coordinator)

    await entity.async_install(None, False)

    assert aioclient_mock.call_count == 0  # nothing sent to the sleeping frame
    assert entity.in_progress
    assert entity.extra_state_attributes["install_queued"] is True
    assert entry.data["pending_firmware_install"] is True  # survives a restart

    # Going offline and posting updates don't hand it over
    assert "install_update" not in await notify("offline")
    assert "install_update" not in await notify("update")
    assert coordinator.firmware_install_queued

    # The next wake gets it, once, and the entity follows the install
    with patch.object(entity, "_async_track_install", _follow_forever):
        reply = await notify("online")
        assert reply["install_update"] is True
        assert "rotate" in reply
        assert not coordinator.firmware_install_queued
        assert entry.data["pending_firmware_install"] is False
        assert entity.in_progress
        assert entity.extra_state_attributes["install_queued"] is False
        assert "install_update" not in await notify("online")
        entity._install_task.cancel()


async def test_install_queued_when_the_frame_just_fell_asleep(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"auto_update": True}, asleep=False)
    aioclient_mock.post(f"{FRAME}/api/ota/check", exc=aiohttp.ClientConnectionError())
    entity = _entity(hass, entry, coordinator)

    await entity.async_install(None, False)

    assert coordinator.firmware_install_queued


async def test_older_firmware_still_gets_an_error(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"deep_sleep_enabled": True})
    entity = _entity(hass, entry, coordinator)

    with pytest.raises(HomeAssistantError, match="asleep"):
        await entity.async_install(None, False)

    assert not coordinator.firmware_install_queued
    assert "pending_firmware_install" not in entry.data


async def test_a_frame_rejecting_the_install_is_not_queued(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    aioclient_mock.post(
        f"{FRAME}/api/ota/check", json={"status": "error", "message": "Battery too low"}
    )
    entity = _entity(hass, entry, coordinator)

    with pytest.raises(HomeAssistantError, match="Battery too low"):
        await entity.async_install(None, False)

    assert not coordinator.firmware_install_queued


async def test_queued_install_survives_a_restart(hass, entry):
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "pending_firmware_install": True}
    )

    coordinator = _coordinator(hass, entry, {"auto_update": False})

    assert coordinator.firmware_install_queued
    assert _entity(hass, entry, coordinator).in_progress


async def test_an_always_on_frame_installs_straight_away(hass, aioclient_mock, entry):
    # Last polled more than two minutes ago, so not "available", but awake
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    assert not coordinator.available
    aioclient_mock.post(
        f"{FRAME}/api/ota/check", json={"status": "success", "update_available": True}
    )
    aioclient_mock.get(f"{FRAME}{API_OTA_STATUS}", json=coordinator.data["ota"])
    aioclient_mock.post(f"{FRAME}/api/ota/update", json={"status": "success"})
    entity = _entity(hass, entry, coordinator)

    with patch.object(entity, "_async_track_install", _follow_forever):
        await entity.async_install(None, False)
        assert not coordinator.firmware_install_queued
        assert entity.in_progress
        entity._install_task.cancel()
    assert aioclient_mock.call_count == 3


async def test_a_queued_install_goes_out_when_the_frame_answers_a_poll(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    aioclient_mock.post(f"{FRAME}/api/ota/check", exc=aiohttp.ClientConnectionError())
    entity = _entity(hass, entry, coordinator)
    await entity.async_install(None, False)
    assert coordinator.firmware_install_queued  # off the network

    aioclient_mock.clear_requests()
    aioclient_mock.post(
        f"{FRAME}/api/ota/check", json={"status": "success", "update_available": True}
    )
    aioclient_mock.get(f"{FRAME}{API_OTA_STATUS}", json=coordinator.data["ota"])
    aioclient_mock.post(f"{FRAME}/api/ota/update", json={"status": "success"})
    with patch.object(entity, "_async_track_install", _follow_forever):
        # Back: a poll succeeds without an online notification
        coordinator._last_update_time = datetime.now()
        coordinator.async_update_listeners()
        if entity._queued_install_task:
            await entity._queued_install_task

        assert not coordinator.firmware_install_queued
        assert aioclient_mock.call_count == 3
        assert entity.in_progress
        entity._install_task.cancel()


async def test_a_queued_install_stays_queued_if_the_frame_drops_again(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    aioclient_mock.post(f"{FRAME}/api/ota/check", exc=aiohttp.ClientConnectionError())
    entity = _entity(hass, entry, coordinator)
    await entity.async_install(None, False)

    coordinator._last_update_time = datetime.now()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert coordinator.firmware_install_queued
    assert aioclient_mock.call_count == 2  # one try each, no retry loop
    assert not entity._installing_queued


async def test_a_queued_install_survives_a_reload_mid_request(hass, aioclient_mock, entry):
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    aioclient_mock.post(f"{FRAME}/api/ota/check", exc=aiohttp.ClientConnectionError())
    entity = _entity(hass, entry, coordinator)
    await entity.async_install(None, False)

    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    with patch.object(entity, "_async_install_now", hang):
        coordinator._last_update_time = datetime.now()
        coordinator.async_update_listeners()
        await started.wait()
        # Running: still shown, and a second install is a no-op
        assert entity.in_progress
        await entity.async_install(None, False)

        entity._queued_install_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entity._queued_install_task

    assert coordinator.firmware_install_queued
    assert entry.data["pending_firmware_install"] is True


async def test_a_successful_poll_means_the_frame_is_awake(hass, aioclient_mock, entry):
    """An online notification lost after an offline one doesn't block installs."""
    coordinator = _coordinator(hass, entry, {"auto_update": False})
    assert coordinator.reported_asleep
    aioclient_mock.get(f"{FRAME}{API_SYSTEM_INFO}", json={"device_id": DEVICE_ID})
    aioclient_mock.get(f"{FRAME}{API_BATTERY}", json={"percentage": 80, "voltage": 3.9})
    aioclient_mock.get(f"{FRAME}{API_SENSOR}", status=404)
    aioclient_mock.get(f"{FRAME}{API_CONFIG}", json={"auto_update": False})
    aioclient_mock.get(f"{FRAME}{API_PROCESSING_SETTINGS}", json={})
    aioclient_mock.get(f"{FRAME}{API_OTA_STATUS}", json={"state": "idle"})
    aioclient_mock.get(f"{FRAME}{API_CURRENT_IMAGE}", status=404)

    await coordinator.async_refresh()

    assert not coordinator.reported_asleep


async def test_an_install_queued_before_a_restart_goes_out_once_added(hass, aioclient_mock, entry):
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "pending_firmware_install": True}
    )
    coordinator = _coordinator(hass, entry, {"auto_update": False}, asleep=False)
    coordinator._last_update_time = datetime.now()  # the first poll found it awake
    aioclient_mock.post(
        f"{FRAME}/api/ota/check", json={"status": "success", "update_available": True}
    )
    aioclient_mock.get(f"{FRAME}{API_OTA_STATUS}", json=coordinator.data["ota"])
    aioclient_mock.post(f"{FRAME}/api/ota/update", json={"status": "success"})
    entity = PhotoFrameFirmwareUpdate(coordinator, entry)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()

    with patch.object(entity, "_async_track_install", _follow_forever):
        entity._install_queued_if_up()  # what async_added_to_hass runs
        await entity._queued_install_task
        assert not coordinator.firmware_install_queued
        assert aioclient_mock.call_count == 3
        entity._install_task.cancel()
