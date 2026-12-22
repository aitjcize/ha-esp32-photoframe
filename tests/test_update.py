"""The Firmware update entity: versions, release notes, installing and following progress."""

from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.const import CONF_PASSWORD
from homeassistant.exceptions import HomeAssistantError

from custom_components.esp32_photoframe import update as update_module
from custom_components.esp32_photoframe.const import API_OTA_STATUS, DOMAIN
from custom_components.esp32_photoframe.coordinator import frame_authorization
from custom_components.esp32_photoframe.update import _GITHUB_RELEASE_API

from .conftest import FRAME

ENTITY = "update.frame_firmware"
NOTES_URL = _GITHUB_RELEASE_API.format(tag="v2.21.0")


def _entity(hass):
    return hass.data["entity_components"]["update"].get_entity(ENTITY)


@pytest.fixture
def fast_polling():
    """Follow an install without waiting five seconds per poll."""
    with patch.object(update_module, "_OTA_POLL_INTERVAL", 0):
        yield


async def _install(hass):
    await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)


async def test_versions_and_attributes(hass, frame, setup_frame):
    state = hass.states.get(ENTITY)

    assert state.state == "on"
    assert state.attributes["installed_version"] == "v2.20.1"
    assert state.attributes["latest_version"] == "v2.21.0"
    assert state.attributes["release_url"] == (
        "https://github.com/aitjcize/esp32-photoframe/releases/tag/v2.21.0"
    )
    assert state.attributes["in_progress"] is False
    assert state.attributes["ota_state"] == "update_available"
    assert state.attributes["ota_error"] is None
    assert state.attributes["install_queued"] is False


async def test_up_to_date_frame(hass, frame, setup_frame):
    # A stale update_available for the version already installed reads as idle
    frame.ota.update(current_version="2.21.0", latest_version="v2.21.0")
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY)
    assert state.attributes["ota_state"] == "idle"
    assert setup_frame.data["ota"]["state"] == "idle"


async def test_unknown_versions_make_it_unavailable(hass, frame, config_entry):
    frame.ota = {"state": "idle"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY).state == "unavailable"
    entity = _entity(hass)
    assert entity.release_url is None
    assert await entity.async_release_notes() is None


async def test_versions_cached_across_a_restart(hass, frame, config_entry, setup_frame):
    assert config_entry.data["cached_ota"] == {
        "current_version": "v2.20.1",
        "latest_version": "v2.21.0",
    }


async def test_release_notes_fetched_once_per_version(hass, aioclient_mock, setup_frame):
    aioclient_mock.get(NOTES_URL, json={"body": "## Fixes"})
    entity = _entity(hass)

    assert await entity.async_release_notes() == "## Fixes"
    assert await entity.async_release_notes() == "## Fixes"

    assert sum(str(url) == NOTES_URL for _, url, _, _ in aioclient_mock.mock_calls) == 1


async def test_release_notes_request_never_carries_the_frame_password(
    hass, aioclient_mock, frame, config_entry
):
    hass.config_entries.async_update_entry(config_entry, options={CONF_PASSWORD: "s3cret"})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    aioclient_mock.get(NOTES_URL, json={"body": "## Fixes"})

    assert await _entity(hass).async_release_notes() == "## Fixes"

    calls = {str(url): headers or {} for _, url, _, headers in aioclient_mock.mock_calls}
    # The frame got the password; GitHub must not
    assert calls[f"{FRAME}{API_OTA_STATUS}"]["Authorization"] == frame_authorization("s3cret")
    assert "Authorization" not in calls[NOTES_URL]


@pytest.mark.parametrize("reply", [{"status": 404}, {"exc": aiohttp.ClientConnectionError()}])
async def test_release_notes_unavailable(hass, aioclient_mock, setup_frame, reply):
    aioclient_mock.get(NOTES_URL, **reply)

    assert await _entity(hass).async_release_notes() is None


async def test_release_without_a_body(hass, aioclient_mock, setup_frame):
    aioclient_mock.get(NOTES_URL, json={"body": ""})

    assert await _entity(hass).async_release_notes() is None


@pytest.mark.parametrize(
    ("final", "message"),
    [
        ({"state": "success"}, None),
        ({"state": "error", "error_message": "flash write failed"}, "flash write failed"),
        ({"state": "idle", "current_version": "v2.21.0"}, None),
    ],
)
async def test_install_follows_the_frame_to_the_end(
    hass, frame, setup_frame, fast_polling, caplog, final, message
):
    progress = iter([{"state": "downloading", "progress_percent": 40}, final])

    async def next_status():
        frame.ota = {**frame.ota, **next(progress, final)}

    polls_before = len(frame.sent("get", API_OTA_STATUS))
    await _install(hass)

    assert frame.sent("post", "/api/ota/check") == [None]
    assert frame.sent("post", "/api/ota/update") == [None]
    entity = _entity(hass)
    assert entity.in_progress

    # Each poll the frame moves on a step; bounded, so a tracker that never
    # stops fails here instead of hanging
    for _ in range(20):
        if entity._install_task is None:
            break
        await next_status()
        await hass.async_block_till_done()
    else:
        pytest.fail("install tracking never finished")

    state = hass.states.get(ENTITY)
    assert state.attributes["in_progress"] is False
    assert state.attributes["ota_state"] == final["state"]
    # It stopped at the frame's final state, not by running out of attempts
    assert "Timed out" not in caplog.text
    assert (
        len(frame.sent("get", API_OTA_STATUS)) - polls_before <= 4
    )  # verify offer, then track install
    if message:
        assert message in caplog.text


async def test_install_progress_is_reported(hass, frame, setup_frame):
    frame.ota.update(state="downloading", progress_percent=42)
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY)
    assert state.attributes["in_progress"] is True
    assert state.attributes["update_percentage"] == 42

    frame.ota.update(progress_percent=0)
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["update_percentage"] is None


async def test_install_while_installing_is_refused(hass, frame, setup_frame):
    frame.ota.update(state="installing")
    await setup_frame.async_refresh()

    with pytest.raises(HomeAssistantError, match="already in progress"):
        await _entity(hass).async_install(None, False)


async def test_install_when_the_frame_finds_nothing(hass, frame, setup_frame):
    frame.ota_check = {"status": "success", "update_available": False}
    frame.ota.update(latest_version="v2.20.1", state="idle")

    with pytest.raises(HomeAssistantError, match="no firmware update"):
        await _install(hass)

    # The entity is brought up to date with what the frame now reports
    assert hass.states.get(ENTITY).state == "off"
    assert frame.sent("post", "/api/ota/update") == []


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda f: f.status.__setitem__(("post", "/api/ota/check"), 500), "HTTP 500"),
        (
            lambda f: setattr(f, "ota_check", {"status": "error"}),
            "Device rejected OTA check",
        ),
    ],
)
async def test_install_errors_from_the_frame(hass, frame, setup_frame, setup, message):
    setup(frame)

    with pytest.raises(HomeAssistantError, match=message):
        await _install(hass)

    assert not setup_frame.firmware_install_queued


async def test_install_with_a_garbled_reply(hass, frame, setup_frame):
    frame.body[("post", "/api/ota/check")] = "<html>oops</html>"

    with pytest.raises(HomeAssistantError, match="unexpected reply"):
        await _install(hass)


async def test_install_with_a_broken_connection(hass, frame, setup_frame):
    with patch.object(setup_frame, "session") as session:
        session.post.side_effect = aiohttp.ClientPayloadError("cut")
        with pytest.raises(HomeAssistantError, match="OTA check failed"):
            await _install(hass)

    assert not setup_frame.firmware_install_queued


async def test_tracking_gives_up_after_its_attempts(hass, frame, setup_frame, fast_polling, caplog):
    with patch.object(update_module, "_OTA_POLL_ATTEMPTS", 3):
        await _install(hass)
        frame.unreachable.add(API_OTA_STATUS)
        entity = _entity(hass)
        for _ in range(20):
            if entity._install_task is None:
                break
            await hass.async_block_till_done()
        else:
            pytest.fail("install tracking never gave up")

    assert "Timed out waiting for firmware update status" in caplog.text
    assert len(frame.sent("get", API_OTA_STATUS)) == 2 + 3  # setup, verify offer, then 3 tries


async def test_tracking_outlives_a_frame_whose_connect_times_out(
    hass, frame, setup_frame, fast_polling, caplog
):
    with patch.object(update_module, "_OTA_POLL_ATTEMPTS", 3):
        await _install(hass)
        frame.timing_out.add(API_OTA_STATUS)
        entity = _entity(hass)
        for _ in range(20):
            if entity._install_task is None:
                break
            await hass.async_block_till_done()
        else:
            pytest.fail("install tracking never gave up")

    # Gave up after its attempts rather than dying on the first timeout (#17)
    assert "Timed out waiting for firmware update status" in caplog.text


async def test_tracking_stops_when_the_frame_goes_to_sleep(
    hass, frame, setup_frame, fast_polling, caplog
):
    frame.ota.update(state="downloading", progress_percent=93)
    await _install(hass)
    entity = _entity(hass)
    assert entity.in_progress

    # The wake restarted into the install and went back to sleep (#17)
    setup_frame._device_online = False
    polls = len(frame.sent("get", API_OTA_STATUS))
    for _ in range(20):
        if entity._install_task is None:
            break
        await hass.async_block_till_done()
    else:
        pytest.fail("install tracking went on after the frame went to sleep")

    assert len(frame.sent("get", API_OTA_STATUS)) - polls <= 1
    assert "Timed out" not in caplog.text


async def test_removing_the_entity_stops_following_the_install(
    hass, frame, config_entry, setup_frame
):
    with patch.object(update_module, "_OTA_POLL_INTERVAL", 3600):
        await _install(hass)
        task = _entity(hass)._install_task
        assert task is not None

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()

    assert task.cancelled()
    assert DOMAIN in hass.data
