"""The firmware channel follows the frame, even across sleep and HA restarts."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.esp32_photoframe.const import (
    API_OTA_CHANNEL,
    API_OTA_STATUS,
    DOMAIN,
)
from custom_components.esp32_photoframe.coordinator import PhotoFrameCoordinator

from .conftest import FRAME

CHANNEL = "select.frame_release_channel"
CHECK = "button.frame_check_for_firmware_updates"
UPDATE = "update.frame_firmware"


@pytest.fixture
def capable(frame):
    frame.ota["channel"] = "stable"
    frame.config["auto_update"] = True
    return frame


def _update(hass):
    return hass.data["entity_components"]["update"].get_entity(UPDATE)


async def _select(hass, option):
    await hass.services.async_call(
        "select", "select_option", {"entity_id": CHANNEL, "option": option}, blocking=True
    )


async def test_only_reported_channels_get_controls(hass, frame, setup_frame):
    for channel in (None, "beta", "dev", "stable", None):
        if channel is None:
            frame.ota.pop("channel", None)
        else:
            frame.ota["channel"] = channel
        await setup_frame.async_refresh()
        await hass.async_block_till_done()
        if channel in ("stable", "dev"):
            assert hass.states.get(CHANNEL).state == channel
            assert hass.states.get(CHECK) is not None
        else:
            assert hass.states.get(CHANNEL) is None
            assert hass.states.get(CHECK) is None


async def test_switch_and_check_are_separate_from_config(hass, capable, config_entry, setup_frame):
    assert hass.states.get(CHANNEL).attributes["options"] == ["stable", "dev"]
    await _select(hass, "dev")
    assert capable.sent("put", API_OTA_CHANNEL) == [{"channel": "dev"}]
    assert not capable.sent("patch", "/api/config")
    assert not capable.sent("post", "/api/ota/check")
    assert config_entry.data["cached_ota"] == {
        "channel": "dev",
        "current_version": "v2.20.1",
        "latest_version": "",
    }
    assert hass.states.get(UPDATE).attributes["latest_version"] is None
    capable.ota.update(latest_version="dev-10abcde", state="update_available")
    await hass.services.async_call("button", "press", {"entity_id": CHECK}, blocking=True)
    assert hass.states.get(UPDATE).state == "on"
    assert not capable.sent("post", "/api/ota/update")


@pytest.mark.parametrize(
    ("installed", "latest", "channel", "state"),
    [
        ("dev-fffffff", "dev-0000000", "dev", "on"),
        ("dev-fffffff", "dev-fffffff", "dev", "off"),
        ("v2.20.1", "dev-0123456", "dev", "on"),
        ("dev-abc1234", "v2.20.1", "stable", "on"),
        ("v2.20.1", "dev-abc1234", "stable", "off"),
    ],
)
async def test_dev_versions_are_identifiers(
    hass, capable, setup_frame, installed, latest, channel, state
):
    capable.ota.update(current_version=installed, latest_version=latest, channel=channel)
    await setup_frame.async_refresh_ota_status()
    assert hass.states.get(UPDATE).state == state
    if latest.startswith("dev-"):
        assert _update(hass).release_url is None
        assert await _update(hass).async_release_notes() is None


@pytest.mark.parametrize("status", [409, 500, 401])
async def test_rejection_is_not_queued(hass, capable, setup_frame, status):
    capable.status[("put", API_OTA_CHANNEL)] = status
    with pytest.raises(HomeAssistantError):
        await _select(hass, "dev")
    assert not setup_frame.pending_channel
    assert hass.states.get(CHANNEL).state == "stable"
    assert _update(hass).latest_version == "v2.21.0"


async def test_channel_waits_for_wake_and_survives_restart(
    hass, capable, config_entry, setup_frame, notify
):
    await notify("offline")
    assert hass.states.get(CHECK).state == "unavailable"
    await _select(hass, "dev")
    assert not capable.sent("put", API_OTA_CHANNEL)
    assert config_entry.data["pending_channel"] == "dev"
    assert hass.states.get(CHANNEL).attributes["pending"]
    assert hass.states.get(CHANNEL).attributes["reported_channel"] == "stable"
    with pytest.raises(HomeAssistantError, match="pending channel"):
        await _update(hass).async_install(None, False)
    capable.status[("put", API_OTA_CHANNEL)] = 409
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    assert coordinator.pending_channel == "dev"
    capable.status.clear()
    await notify("online", ota_channel="stable")
    assert not coordinator.pending_channel
    assert capable.ota["channel"] == "dev"
    assert not hass.states.get(CHANNEL).attributes["pending"]
    assert not capable.sent("patch", "/api/config")


async def test_offline_retry_and_supersession(hass, capable, setup_frame):
    capable.timing_out.add(API_OTA_CHANNEL)
    await _select(hass, "dev")
    assert setup_frame.pending_channel == "dev"
    await _select(hass, "stable")
    capable.timing_out.clear()
    await setup_frame.async_refresh()
    assert not setup_frame.pending_channel
    assert capable.ota["channel"] == "stable"


async def test_poll_does_not_restore_old_offer(hass, capable, setup_frame):
    # The slower image fetch finishes after a successful switch.
    start = asyncio.Event()
    done = asyncio.Event()

    async def wait_image():
        start.set()
        await done.wait()

    with patch.object(setup_frame, "fetch_current_image", wait_image):
        poll = asyncio.create_task(setup_frame.async_refresh())
        await start.wait()
        await _select(hass, "dev")
        done.set()
        await poll
    assert setup_frame.data["ota"]["channel"] == "dev"
    assert not _update(hass).latest_version


async def test_install_binds_the_accepted_offer(hass, capable, setup_frame, aioclient_mock):
    await _update(hass).async_install(None, False)
    headers = [
        headers
        for _, url, _, headers in aioclient_mock.mock_calls
        if str(url) == f"{FRAME}/api/ota/update"
    ]
    assert len(headers) == 1
    assert headers[0]["X-OTA-Channel"] == "stable"
    assert headers[0]["X-OTA-Version"] == "v2.21.0"


@pytest.mark.parametrize("change", [{"channel": "dev"}, {"latest_version": "v2.22.0"}])
async def test_install_declines_a_replaced_offer(hass, capable, setup_frame, change):
    capable.ota.update(change)
    with pytest.raises(HomeAssistantError, match="offer changed"):
        await _update(hass).async_install(None, False)
    assert not capable.sent("post", "/api/ota/update")


async def test_queued_install_survives_restart_with_its_target(
    hass, capable, setup_frame, notify, config_entry
):
    await notify("offline")
    await _update(hass).async_install(None, False)
    restarted = PhotoFrameCoordinator(hass, config_entry)
    assert restarted.firmware_install_target == ("stable", "v2.21.0")
    reply = await notify("online", ota_channel="stable")
    assert reply == {
        "rotate": True,
        "install_update": True,
        "install_channel": "stable",
        "install_version": "v2.21.0",
    }
    assert not setup_frame.firmware_install_queued
    assert not capable.sent("post", "/api/ota/update")


async def test_queued_install_does_not_follow_a_channel_change(hass, capable, setup_frame, notify):
    await notify("offline")
    await _update(hass).async_install(None, False)
    capable.ota.update(channel="dev", latest_version="dev-123abc4")
    reply = await notify("online", ota_channel="dev")
    assert "install_update" not in reply
    assert not setup_frame.firmware_install_queued
    assert not capable.sent("post", "/api/ota/update")


async def test_choosing_a_channel_cancels_queued_install(hass, capable, setup_frame, notify):
    await notify("offline")
    await _update(hass).async_install(None, False)
    await _select(hass, "dev")
    assert not setup_frame.firmware_install_queued
    assert "install_update" not in await notify("online", ota_channel="stable")
    assert not capable.sent("post", "/api/ota/update")


async def test_early_firmware_uses_guarded_http_on_wake(
    hass, capable, setup_frame, notify, aioclient_mock
):
    await notify("offline")
    await _update(hass).async_install(None, False)
    assert "install_update" not in await notify("online")
    await hass.async_block_till_done()
    assert not setup_frame.firmware_install_queued
    [headers] = [
        headers
        for _, url, _, headers in aioclient_mock.mock_calls
        if str(url) == f"{FRAME}/api/ota/update"
    ]
    assert headers["X-OTA-Channel"] == "stable"
    assert headers["X-OTA-Version"] == "v2.21.0"


async def test_replaced_frame_does_not_receive_a_channel_selection(
    hass, capable, setup_frame, notify
):
    await notify("offline")
    await _select(hass, "dev")
    capable.ota["device_id"] = "0123456789ab"
    await notify("online", ota_channel="stable")
    assert not setup_frame.pending_channel
    assert not capable.sent("put", API_OTA_CHANNEL)


async def test_lost_notification_retries_on_poll(hass, capable, setup_frame):
    capable.unreachable.add(API_OTA_CHANNEL)
    await _select(hass, "dev")
    assert setup_frame.pending_channel == "dev"
    capable.unreachable.clear()
    await setup_frame.async_refresh()
    assert not setup_frame.pending_channel
    assert capable.ota["channel"] == "dev"


async def test_decline_unverifiable_offer(hass, capable, setup_frame):
    capable.ota["channel"] = "unknown"
    with pytest.raises(HomeAssistantError, match="did not report"):
        await _update(hass).async_install(None, False)
    assert not capable.sent("post", "/api/ota/update")
    capable.timing_out.add(API_OTA_STATUS)
    with pytest.raises(HomeAssistantError, match="did not report"):
        await hass.services.async_call("button", "press", {"entity_id": CHECK}, blocking=True)


async def test_block_old_request_after_upgrade(hass, frame, setup_frame, notify):
    setup_frame._last_config_data["auto_update"] = False
    await notify("offline")
    await _update(hass).async_install(None, False)
    frame.ota["channel"] = "stable"
    assert "install_update" not in await notify("online", ota_channel="stable")
    assert not setup_frame.firmware_install_queued
    assert not frame.sent("post", "/api/ota/update")


async def test_reject_invalid_channel_and_unchecked_offer(hass, capable, setup_frame):
    with pytest.raises(HomeAssistantError, match="Unsupported"):
        await setup_frame.async_set_channel("beta")
    await _select(hass, "dev")
    with pytest.raises(HomeAssistantError, match="Check for firmware"):
        await _update(hass).async_install(None, False)


async def test_clear_stale_queued_install_on_poll(hass, capable, setup_frame, notify):
    await notify("offline")
    await _update(hass).async_install(None, False)
    capable.ota["latest_version"] = "v2.21.1"
    await setup_frame.async_refresh()
    assert not setup_frame.firmware_install_queued
    assert not capable.sent("post", "/api/ota/update")


async def test_check_device_before_changing_channel(hass, capable, setup_frame):
    capable.ota["device_id"] = "0123456789ab"
    with pytest.raises(HomeAssistantError, match="Could not verify"):
        await _select(hass, "dev")
    assert not capable.sent("put", API_OTA_CHANNEL)
    assert not setup_frame.pending_channel


async def test_status_timeout_queues_selection(hass, capable, setup_frame):
    capable.timing_out.add(API_OTA_STATUS)
    await _select(hass, "dev")
    assert not capable.sent("put", API_OTA_CHANNEL)
    assert setup_frame.pending_channel == "dev"


@pytest.mark.parametrize("sleeping", (True, False))
async def test_verify_early_firmware_identity(hass, capable, setup_frame, notify, sleeping):
    capable.system_info["device_id"] = "deadbeefdead"
    if sleeping:
        await notify("offline")
        await _select(hass, "dev")
        await notify("online", ota_channel="stable")
    else:
        with pytest.raises(HomeAssistantError, match="Could not verify"):
            await _select(hass, "dev")
    assert not capable.sent("put", API_OTA_CHANNEL)
    assert not setup_frame.pending_channel


async def test_verification_timeout_preserves_offer(hass, capable, setup_frame, notify):
    await notify("offline")
    await _update(hass).async_install(None, False)
    capable.timing_out.add(API_OTA_STATUS)
    await notify("online")
    assert setup_frame.firmware_install_queued
    assert setup_frame.firmware_install_target == ("stable", "v2.21.0")
    assert not capable.sent("post", "/api/ota/update")


async def test_select_same_channel_preserves_offer(hass, capable, setup_frame, notify):
    await notify("offline")
    await _update(hass).async_install(None, False)
    await _select(hass, "stable")
    assert setup_frame.firmware_install_queued
    assert not setup_frame.pending_channel


async def test_check_reports_manifest_error(hass, capable, setup_frame):
    capable.ota.update(state="error", error_message="Could not download manifest")
    with pytest.raises(HomeAssistantError, match="Could not download manifest"):
        await hass.services.async_call("button", "press", {"entity_id": CHECK}, blocking=True)


async def test_handover_stops_tracking_replaced_offer(hass, capable, setup_frame, notify, caplog):
    await notify("offline")
    await _update(hass).async_install(None, False)
    capable.ota.update(latest_version="v2.23.0")
    with patch("custom_components.esp32_photoframe.update._OTA_POLL_INTERVAL", 0):
        reply = await notify("online", ota_channel="stable")
        assert reply["install_version"] == "v2.21.0"
        entity = _update(hass)
        if entity._install_task:
            await entity._install_task
        assert not entity.in_progress
    assert "offer changed" in caplog.text


async def test_select_same_channel_checks_live_frame(hass, capable, setup_frame):
    capable.ota["channel"] = "dev"  # An edit in the frame web UI between polls.
    await _select(hass, "stable")
    assert capable.sent("put", API_OTA_CHANNEL) == [{"channel": "stable"}]


async def test_tracking_waits_for_boot_check(hass, capable, setup_frame, notify, caplog):
    await notify("offline")
    await _update(hass).async_install(None, False)
    offer = {"channel": "stable", "state": "update_available", "latest_version": "v2.23.0"}
    states = [offer, offer, {"state": "checking"}, {"state": "downloading"}, {"state": "success"}]
    with patch("custom_components.esp32_photoframe.update._OTA_POLL_INTERVAL", 0), patch.object(
        setup_frame,
        "async_refresh_ota_status",
        side_effect=states,
    ) as poll:
        await notify("online", ota_channel="stable")
        entity = _update(hass)
        if entity._install_task:
            await entity._install_task
        assert poll.await_count == len(states)
        assert "offer changed" not in caplog.text


async def test_direct_install_stops_on_first_completed_poll(hass, capable, setup_frame):
    entity = _update(hass)
    installed = {**capable.ota, "state": "idle", "current_version": "v2.21.0"}
    with patch("custom_components.esp32_photoframe.update._OTA_POLL_INTERVAL", 0), patch.object(
        setup_frame, "async_refresh_ota_status", side_effect=[capable.ota, installed]
    ) as poll:
        await entity.async_install(None, False)
        await entity._install_task
        assert poll.await_count == 2
        assert not entity.in_progress
