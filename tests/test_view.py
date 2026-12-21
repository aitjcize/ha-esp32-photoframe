"""The image view's media sources and the notify endpoint's replies."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe import view
from custom_components.esp32_photoframe.const import (
    API_CONFIG,
    CONF_HA_URL,
    CONF_HOST,
    CONF_IMAGE_TOKEN,
    DOMAIN,
    IMAGE_ENDPOINT_PATH,
)
from custom_components.esp32_photoframe.view import (
    PhotoFrameImageView,
    PhotoFrameNotifyView,
    etag_matches,
    image_etag,
    should_chime,
    should_rotate,
)

from .conftest import DEVICE_ID

TOKEN = "tok-living"
PICTURE = "/api/image_proxy/image.snapshot?token=abc"


@pytest.fixture
async def client(hass, hass_client_no_auth):
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(PhotoFrameImageView(hass))
    return await hass_client_no_auth()


def _frame(hass, media_entity_id, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "http://192.168.1.50", CONF_HA_URL: "x", CONF_IMAGE_TOKEN: TOKEN},
        options={"use_ha_images": True, "media_entity_id": media_entity_id, **options},
    )
    entry.add_to_hass(hass)
    return entry


async def _get(client, headers=None):
    resp = await client.get(f"{IMAGE_ENDPOINT_PATH}/{TOKEN}", headers=headers)
    return resp.status, await resp.read(), resp.headers


async def test_image_entity_as_the_source(hass, client, aioclient_mock):
    hass.config.internal_url = "http://ha.local:8123"
    hass.states.async_set("image.snapshot", "x", {"entity_picture": PICTURE})
    aioclient_mock.get(
        f"http://ha.local:8123{PICTURE}",
        content=b"png-bytes",
        headers={"Content-Type": "image/png"},
    )
    _frame(hass, "image.snapshot")

    status, body, headers = await _get(client)

    assert status == 200
    assert body == b"png-bytes"
    assert headers["Content-Type"] == "image/png"
    assert headers["X-Content-Type-Options"] == "nosniff"


async def test_image_entity_with_an_absolute_picture_url(hass, client, aioclient_mock):
    hass.states.async_set("image.remote", "x", {"entity_picture": "http://cdn.example/a.jpg"})
    aioclient_mock.get(
        "http://cdn.example/a.jpg", content=b"jpeg", headers={"Content-Type": "text/html"}
    )
    _frame(hass, "image.remote")

    status, body, headers = await _get(client)

    # Served, but never as HTML from Home Assistant's origin
    assert (status, body) == (200, b"jpeg")
    assert headers["Content-Type"] == "application/octet-stream"


@pytest.mark.parametrize(
    ("media", "state", "reply", "expected"),
    [
        ("", None, None, 404),  # nothing configured
        ("camera.gone", None, None, 404),
        ("image.blank", {}, None, 404),  # no picture yet
        ("image.snapshot", {"entity_picture": PICTURE}, {"status": 403}, 403),
        (
            "image.snapshot",
            {"entity_picture": PICTURE},
            {"exc": aiohttp.ClientConnectionError()},
            500,
        ),
        ("sensor.temperature", {}, None, 400),
    ],
)
async def test_image_source_failures(hass, client, aioclient_mock, media, state, reply, expected):
    if state is not None:
        hass.states.async_set(media, "x", state)
    if reply is not None:
        aioclient_mock.get(f"http://localhost:8123{PICTURE}", **reply)
    _frame(hass, media)

    status, _, _ = await _get(client)

    assert status == expected


async def test_camera_failure_is_a_server_error(hass, client):
    camera = ModuleType("homeassistant.components.camera")
    camera.async_get_image = AsyncMock(side_effect=RuntimeError("no stream"))
    hass.states.async_set("camera.front", "idle")
    _frame(hass, "camera.front")

    with patch.dict(sys.modules, {"homeassistant.components.camera": camera}):
        status, _, _ = await _get(client)

    assert status == 500


def _serve_picture(hass, aioclient_mock, content):
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"http://localhost:8123{PICTURE}", content=content, headers={"Content-Type": "image/png"}
    )


async def test_the_frame_revalidates_with_the_etag(hass, client, aioclient_mock):
    """An unchanged image is a 304 without a body, so the frame skips the refresh."""
    hass.states.async_set("image.snapshot", "x", {"entity_picture": PICTURE})
    _serve_picture(hass, aioclient_mock, b"first")
    _frame(hass, "image.snapshot")

    status, body, headers = await _get(client)
    assert (status, body) == (200, b"first")
    etag = headers["ETag"]
    assert etag == image_etag(b"first")

    status, body, headers = await _get(client, {"If-None-Match": etag})
    assert (status, body) == (304, b"")
    assert headers["ETag"] == etag
    assert headers["Cache-Control"] == "no-cache, no-store, must-revalidate"

    _serve_picture(hass, aioclient_mock, b"second")
    status, body, headers = await _get(client, {"If-None-Match": etag})
    assert (status, body) == (200, b"second")
    assert headers["ETag"] not in (etag, None)


async def test_a_camera_image_carries_an_etag(hass, client):
    camera = ModuleType("homeassistant.components.camera")
    camera.async_get_image = AsyncMock(
        return_value=SimpleNamespace(content=b"jpeg", content_type="image/jpeg")
    )
    hass.states.async_set("camera.front", "idle")
    _frame(hass, "camera.front")

    with patch.dict(sys.modules, {"homeassistant.components.camera": camera}):
        first = await _get(client)
        second = await _get(client, {"If-None-Match": image_etag(b"jpeg")})

    assert first[:2] == (200, b"jpeg")
    assert first[2]["ETag"] == image_etag(b"jpeg")
    assert second[:2] == (304, b"")


def test_the_etag_is_strong_and_stable():
    assert image_etag(b"x") == image_etag(b"x")
    assert image_etag(b"x") != image_etag(b"y")
    assert image_etag(b"x").startswith('"') and image_etag(b"x").endswith('"')
    assert len(image_etag(b"x")) == 18


@pytest.mark.parametrize(
    ("header", "matches"),
    [
        (None, False),
        ("", False),
        ('"abc"', True),
        (' "abc" ', True),
        ('"old", "abc"', True),
        ('"old","other"', False),
        ('W/"abc"', False),  # weak: never from the frame
        ("abc", False),  # unquoted: malformed
        ("*", False),
    ],
)
def test_if_none_match(header, matches):
    assert etag_matches(header, '"abc"') is matches


async def test_a_new_image_asks_for_the_chime(hass, client, aioclient_mock):
    """The chime rides on a 200 only, and never changes the ETag."""
    hass.states.async_set("image.snapshot", "x", {"entity_picture": PICTURE})
    hass.states.async_set("input_boolean.chime", "on")
    _serve_picture(hass, aioclient_mock, b"first")
    _frame(hass, "image.snapshot", chime_entity="input_boolean.chime")

    status, _, headers = await _get(client)
    assert status == 200
    assert headers["X-Photoframe-Chime"] == "1"
    etag = headers["ETag"]

    status, _, headers = await _get(client, {"If-None-Match": etag})
    assert status == 304
    assert "X-Photoframe-Chime" not in headers

    hass.states.async_set("input_boolean.chime", "off")
    status, _, headers = await _get(client)
    assert status == 200
    assert "X-Photoframe-Chime" not in headers
    assert headers["ETag"] == etag


async def test_a_camera_image_asks_for_the_chime(hass, client):
    camera = ModuleType("homeassistant.components.camera")
    camera.async_get_image = AsyncMock(
        return_value=SimpleNamespace(content=b"jpeg", content_type="image/jpeg")
    )
    hass.states.async_set("camera.front", "idle")
    hass.states.async_set("binary_sensor.awake", "on")
    _frame(hass, "camera.front", chime_entity="binary_sensor.awake")

    with patch.dict(sys.modules, {"homeassistant.components.camera": camera}):
        _, _, headers = await _get(client)

    assert headers["X-Photoframe-Chime"] == "1"


@pytest.mark.parametrize(
    ("entity", "state", "chime"),
    [
        ("", None, False),
        ("input_boolean.chime", "on", True),
        ("input_boolean.chime", "off", False),
        ("binary_sensor.awake", "on", True),
        ("binary_sensor.awake", "unavailable", False),  # fails quiet
        ("binary_sensor.awake", "unknown", False),
        ("binary_sensor.missing", None, False),
    ],
)
async def test_chime_gate(hass, entity, state, chime):
    entry = MockConfigEntry(domain=DOMAIN, options={"chime_entity": entity})
    if state is not None:
        hass.states.async_set(entity, state)

    assert should_chime(hass, entry) is chime


@pytest.mark.parametrize(
    ("sensor", "state", "rotate"),
    [
        ("", None, True),
        ("binary_sensor.home", "on", True),
        ("binary_sensor.home", "off", False),
        ("binary_sensor.home", "unavailable", True),
        ("binary_sensor.missing", None, True),
    ],
)
async def test_rotation_gate(hass, sensor, state, rotate):
    entry = MockConfigEntry(domain=DOMAIN, options={"rotate_sensor": sensor})
    if state is not None:
        hass.states.async_set(sensor, state)

    assert should_rotate(hass, entry) is rotate


async def test_notify_reply_carries_the_rotation_gate(hass, config_entry, notify):
    hass.config_entries.async_update_entry(
        config_entry, options={"rotate_sensor": "binary_sensor.home"}
    )
    hass.states.async_set("binary_sensor.home", "off")

    assert await notify("online") == {"rotate": False}


async def test_update_notification_pushes_and_refreshes(hass, frame, notify):
    coordinator = hass.data[DOMAIN]["frame1"]
    await notify("offline")
    frame.unreachable.add("*")
    await coordinator.async_set_config({"ntp_server": "time.example"})
    frame.unreachable.clear()
    frame.battery["battery_level"] = 12

    reply = await notify("update")

    assert reply == {"rotate": True}
    assert frame.sent("patch", API_CONFIG) == [{"ntp_server": "time.example"}]
    assert hass.states.get("sensor.frame_battery_level").state == "12"
    assert hass.states.get("sensor.frame_online").state == "on"


async def test_notify_for_an_unknown_frame(hass, hass_client_no_auth, setup_frame):
    client = await hass_client_no_auth()

    resp = await client.post(
        "/api/esp32_photoframe/notify", json={"device_id": "001122334455", "state": "online"}
    )

    assert resp.status == 404


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]"])
async def test_notify_with_a_bad_body(hass, hass_client_no_auth, setup_frame, body):
    client = await hass_client_no_auth()

    resp = await client.post("/api/esp32_photoframe/notify", data=body)

    assert resp.status == 400


async def test_notify_from_a_stranger_warns_once(
    hass, hass_client_no_auth, frame, setup_frame, caplog
):
    """Notifications from another address only prompt a poll, and warn once per interval."""
    view._wrong_address_logged.clear()
    frame.system_info["ip"] = "192.168.1.77"  # not where the test client posts from
    await setup_frame.async_refresh()
    client = await hass_client_no_auth()

    levels = []
    for _ in range(2):
        caplog.clear()
        resp = await client.post(
            "/api/esp32_photoframe/notify", json={"device_id": DEVICE_ID, "state": "offline"}
        )
        assert await resp.json() == {"rotate": True}
        await hass.async_block_till_done()
        levels += [r.levelname for r in caplog.records if "not the frame's address" in r.message]

    assert levels == ["WARNING", "INFO"]
    assert not setup_frame.reported_asleep  # a stranger can't put it to sleep


async def test_offline_from_another_address_counts_once_the_frame_stops_answering(
    hass, hass_client_no_auth, frame, setup_frame
):
    """Behind a proxy the notice can't be traced to the frame; its silence confirms it (#16)."""
    frame.system_info["ip"] = "192.168.1.77"  # not where the test client posts from
    await setup_frame.async_refresh()
    frame.unreachable.add("*")  # asleep by the time HA checks
    client = await hass_client_no_auth()

    resp = await client.post(
        "/api/esp32_photoframe/notify", json={"device_id": DEVICE_ID, "state": "offline"}
    )
    assert resp.status == 200
    await hass.async_block_till_done()

    assert setup_frame.reported_asleep
    assert not setup_frame.available


async def test_notify_handler_errors_are_a_bad_request(hass):
    """Anything that goes wrong inside the handler is a 400, never a 500."""
    request = SimpleNamespace(json=AsyncMock(return_value={"device_id": DEVICE_ID}))
    with patch(
        "custom_components.esp32_photoframe.view.find_coordinator_by_device_id",
        side_effect=RuntimeError("boom"),
    ):
        response = await PhotoFrameNotifyView(hass).post(request)

    assert response.status == 400
