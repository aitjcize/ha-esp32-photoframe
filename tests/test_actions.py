"""Buttons, the image entity and the integration's services."""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import (
    API_CONFIG,
    API_CURRENT_IMAGE,
    API_DISPLAY_IMAGE,
    API_SYSTEM_INFO,
    DOMAIN,
)
from custom_components.esp32_photoframe.coordinator import cached_image_path
from custom_components.esp32_photoframe.timezones import OPTION_TIMEZONE_NAME

from .conftest import FakeFrame


async def _until(condition, attempts=200):
    """Let fire-and-forget tasks run until ``condition()`` holds."""
    for _ in range(attempts):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


async def _press(hass, entity_id):
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)


@pytest.fixture
def camera():
    """A stand-in for homeassistant.components.camera (its real import needs turbojpeg)."""
    module = ModuleType("homeassistant.components.camera")
    module.async_get_image = AsyncMock(
        return_value=SimpleNamespace(content=b"camera-jpeg", content_type="image/jpeg")
    )
    with patch.dict(sys.modules, {"homeassistant.components.camera": module}):
        yield module


# --- Buttons ------------------------------------------------------------------


async def test_rotate_button_rotates_then_refreshes(hass, frame, setup_frame):
    polls_before = len(frame.sent("get", API_SYSTEM_INFO))

    await _press(hass, "button.frame_rotate_image")
    await _until(lambda: len(frame.sent("get", API_SYSTEM_INFO)) > polls_before)

    assert frame.sent("post", "/api/rotate") == [None]


@pytest.mark.parametrize(
    ("entity_id", "path"),
    [("button.frame_rotate_image", "/api/rotate"), ("button.frame_enter_deep_sleep", "/api/sleep")],
)
@pytest.mark.parametrize("failure", ["status", "unreachable"])
async def test_button_failures_are_logged_not_raised(
    hass, frame, setup_frame, caplog, entity_id, path, failure
):
    if failure == "status":
        frame.status[("post", path)] = 500
    else:
        frame.unreachable.add(path)

    await _press(hass, entity_id)
    await _until(lambda: "Failed to trigger" in caplog.text)

    assert len(frame.sent("post", path)) == 1


async def test_button_unexpected_error_is_logged(hass, frame, setup_frame, caplog):
    with patch.object(setup_frame, "session") as session:
        session.post.side_effect = RuntimeError("boom")
        await _press(hass, "button.frame_rotate_image")
        await _press(hass, "button.frame_enter_deep_sleep")
        await _until(lambda: caplog.text.count("unexpected error") == 2)


async def test_sleep_button_asks_the_frame_to_sleep(hass, frame, setup_frame, caplog):
    await _press(hass, "button.frame_enter_deep_sleep")
    await _until(lambda: "Device entering deep sleep" in caplog.text)

    assert frame.sent("post", "/api/sleep") == [None]


async def test_rotate_and_sleep_need_the_frame_awake(hass, frame, notify):
    await notify("offline")

    assert hass.states.get("button.frame_rotate_image").state == "unavailable"
    assert hass.states.get("button.frame_enter_deep_sleep").state == "unavailable"
    # Refreshing is how a user checks whether it came back
    assert hass.states.get("button.frame_refresh_status").state != "unavailable"


async def test_refresh_button_polls_the_frame(hass, frame, setup_frame):
    frame.battery["battery_level"] = 42

    await _press(hass, "button.frame_refresh_status")
    await hass.async_block_till_done()

    assert hass.states.get("sensor.frame_battery_level").state == "42"


async def test_use_ha_time_zone_button(hass, frame, config_entry, setup_frame):
    await hass.config.async_set_time_zone("America/New_York")

    await _press(hass, "button.frame_use_home_assistant_time_zone")
    await hass.async_block_till_done()

    assert frame.sent("patch", API_CONFIG) == [{"timezone": "EST5EDT,M3.2.0,M11.1.0"}]
    assert config_entry.options[OPTION_TIMEZONE_NAME] == "America/New_York"
    assert hass.states.get("text.frame_time_zone").state == "America/New_York"


async def test_use_ha_time_zone_button_with_an_unusable_zone(hass, frame, setup_frame):
    hass.config.time_zone = "Nowhere/Special"

    with pytest.raises(HomeAssistantError, match="Nowhere/Special"):
        await _press(hass, "button.frame_use_home_assistant_time_zone")

    assert frame.sent("patch", API_CONFIG) == []


# --- Image entity -------------------------------------------------------------


async def test_image_entity_serves_the_frames_picture(hass, hass_client, frame, setup_frame):
    client = await hass_client()

    resp = await client.get("/api/image_proxy/image.frame_current_image")
    assert resp.status == 200
    assert await resp.read() == b"\xff\xd8first-image"


async def test_new_picture_updates_the_image_entity(hass, hass_client, frame, setup_frame):
    client = await hass_client()
    before = hass.states.get("image.frame_current_image").state

    frame.image = b"\xff\xd8second-image"
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("image.frame_current_image").state != before
    resp = await client.get("/api/image_proxy/image.frame_current_image")
    assert await resp.read() == b"\xff\xd8second-image"


async def test_unchanged_picture_keeps_the_timestamp(hass, frame, setup_frame):
    before = hass.states.get("image.frame_current_image").state

    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("image.frame_current_image").state == before


async def test_picture_saved_last_session_shows_while_the_frame_sleeps(
    hass, hass_client, frame, config_entry
):
    await hass.async_add_executor_job(
        Path(cached_image_path(hass, config_entry.entry_id)).write_bytes, b"saved-image"
    )
    frame.unreachable.add("*")

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("image.frame_current_image").state != "unavailable"
    client = await hass_client()
    resp = await client.get("/api/image_proxy/image.frame_current_image")
    assert await resp.read() == b"saved-image"


async def test_image_entity_fetches_when_nothing_is_cached(hass, hass_client, frame, config_entry):
    frame.image = None  # 404: nothing on screen yet
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    assert coordinator._cached_image is None

    frame.image = b"late-image"
    client = await hass_client()
    resp = await client.get("/api/image_proxy/image.frame_current_image")

    assert await resp.read() == b"late-image"


async def test_image_entity_unavailable_without_frame_or_picture(hass, frame, config_entry):
    frame.image = None
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][config_entry.entry_id]

    coordinator.last_update_success = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert hass.states.get("image.frame_current_image").state == "unavailable"


# --- Services -----------------------------------------------------------------


async def test_rotate_service(hass, frame, setup_frame):
    await hass.services.async_call(DOMAIN, "rotate", {}, blocking=True)

    assert frame.sent("post", "/api/rotate") == [None]


@pytest.mark.parametrize("failure", ["status", "unreachable"])
async def test_rotate_service_failure_is_logged(hass, frame, setup_frame, caplog, failure):
    if failure == "status":
        frame.status[("post", "/api/rotate")] = 503
    else:
        frame.unreachable.add("/api/rotate")

    await hass.services.async_call(DOMAIN, "rotate", {}, blocking=True)

    assert "Failed to trigger rotation" in caplog.text


async def test_display_image_sends_the_camera_picture(hass, frame, setup_frame, camera):
    hass.states.async_set("camera.front", "idle")

    await hass.services.async_call(
        DOMAIN, "display_image", {"entity_id": "camera.front"}, blocking=True
    )

    assert frame.sent("post", API_DISPLAY_IMAGE) == [b"camera-jpeg"]


@pytest.mark.parametrize(
    ("entity_id", "message"),
    [("camera.missing", "not found"), ("sensor.frame_battery_level", "is not a camera")],
)
async def test_display_image_needs_an_existing_camera(
    hass, frame, setup_frame, camera, caplog, entity_id, message
):
    await hass.services.async_call(DOMAIN, "display_image", {"entity_id": entity_id}, blocking=True)

    assert frame.sent("post", API_DISPLAY_IMAGE) == []
    assert message in caplog.text


async def test_display_image_camera_failure_is_logged(hass, frame, setup_frame, camera, caplog):
    hass.states.async_set("camera.front", "idle")
    camera.async_get_image.side_effect = HomeAssistantError("no stream")

    await hass.services.async_call(
        DOMAIN, "display_image", {"entity_id": "camera.front"}, blocking=True
    )

    assert frame.sent("post", API_DISPLAY_IMAGE) == []
    assert "no stream" in caplog.text


@pytest.mark.parametrize("failure", ["status", "unreachable"])
async def test_display_image_frame_failure_is_logged(
    hass, frame, setup_frame, camera, caplog, failure
):
    hass.states.async_set("camera.front", "idle")
    if failure == "status":
        frame.status[("post", API_DISPLAY_IMAGE)] = 500
    else:
        frame.unreachable.add(API_DISPLAY_IMAGE)

    await hass.services.async_call(
        DOMAIN, "display_image", {"entity_id": "camera.front"}, blocking=True
    )

    assert "Failed to display image" in caplog.text


async def test_services_of_frames_loading_together(hass, aioclient_mock):
    """After a restart all frames load at once; the services act on the first."""
    frames = []
    for n in (1, 2, 3):
        frame = FakeFrame(aioclient_mock, host=f"http://192.168.1.{n}")
        device_id = f"11223344556{n}"
        frame.system_info.update(device_id=device_id, device_name=f"Frame {n}")
        frames.append(frame)
        MockConfigEntry(
            domain=DOMAIN,
            data={"host": frame.host, "device_name": f"Frame {n}", "device_id": device_id},
            entry_id=f"frame{n}",
        ).add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    for service in ("rotate", "display_image", "wake"):
        assert hass.services.has_service(DOMAIN, service)
    await hass.services.async_call(DOMAIN, "rotate", {}, blocking=True)
    rotated = [str(c[1]) for c in aioclient_mock.mock_calls if str(c[1]).endswith("/api/rotate")]
    assert rotated == ["http://192.168.1.1/api/rotate"]


async def test_services_without_a_loaded_frame(hass):
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.services.has_service(DOMAIN, "wake")
    with pytest.raises(HomeAssistantError, match="No photo frame is loaded"):
        await hass.services.async_call(DOMAIN, "rotate", {}, blocking=True)


async def test_current_image_errors_keep_the_cached_picture(hass, frame, setup_frame):
    for status in (404, 500):
        frame.status[("get", API_CURRENT_IMAGE)] = status
        await setup_frame.async_refresh()
        assert setup_frame._cached_image == b"\xff\xd8first-image"

    frame.status.clear()
    frame.unreachable.add(API_CURRENT_IMAGE)
    await setup_frame.async_refresh()
    assert setup_frame._cached_image == b"\xff\xd8first-image"
    # The last poll still found the frame up
    assert setup_frame._last_update_time > datetime.now() - timedelta(minutes=1)


async def test_display_image_reports_success(hass, frame, setup_frame):
    assert await setup_frame.async_display_image(b"jpeg") is True
    frame.unreachable.add(API_DISPLAY_IMAGE)
    assert await setup_frame.async_display_image(b"jpeg") is False
    with patch.object(setup_frame, "session") as session:
        session.post.side_effect = aiohttp.ClientPayloadError("cut")
        assert await setup_frame.async_display_image(b"jpeg") is False
