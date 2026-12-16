"""Small hardening of what the integration stores, serves and logs.

- The image view serves only image types, never sniffed: an image source
  answering HTML would otherwise be served from Home Assistant's origin.
- The frame's secrets (its server token, custom header, AI keys) stay out of
  the config entry's cached config, and so out of .storage and backups.
- An entry takes the device_id its host reports only when it is well formed
  and no other entry has it: notifications are routed by device_id.
"""

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import CONF_HOST, DOMAIN
from custom_components.esp32_photoframe.coordinator import PhotoFrameCoordinator
from custom_components.esp32_photoframe.view import _image_response


def test_image_response_types():
    assert _image_response(b"x", "image/png").content_type == "image/png"
    assert _image_response(b"x", "image/jpeg; charset=binary").content_type == "image/jpeg"
    for bad in ("text/html", "image/svg+xml", "", None):
        response = _image_response(b"<script>", bad)
        assert response.content_type == "application/octet-stream", bad
    assert _image_response(b"x", "image/png").headers["X-Content-Type-Options"] == "nosniff"


def _entry(hass, entry_id, device_id, host="http://frame.local"):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: host, "device_id": device_id}, entry_id=entry_id
    )
    entry.add_to_hass(hass)
    return entry


async def test_cached_config_leaves_out_secrets(hass):
    entry = _entry(hass, "f1", "aabbccddeeff")
    coordinator = PhotoFrameCoordinator(hass, entry)
    coordinator._last_config_data = {
        "image_url": "http://server/image",
        "access_token": "device-jwt",
        "http_header_key": "X-Api-Key",
        "http_header_value": "secret-value",
        "openai_api_key": "sk-x",
        "google_api_key": "g-x",
    }
    coordinator._save_cached_config()
    assert entry.data["cached_config"] == {
        "image_url": "http://server/image",
        "http_header_key": "X-Api-Key",
    }
    await coordinator.async_shutdown()


async def test_device_id_switch_refuses_another_frames_id(hass):
    _entry(hass, "f1", "aabbccddeeff")
    other = _entry(hass, "f2", "112233445566", host="http://other.local")
    coordinator = PhotoFrameCoordinator(hass, other)
    assert not coordinator._can_take_device_id("aabbccddeeff")  # f1's
    assert not coordinator._can_take_device_id("not-a-mac")
    assert not coordinator._can_take_device_id("AABBCCDDEEFF0")
    assert coordinator._can_take_device_id("0a0b0c0d0e0f")  # a swapped frame
    await coordinator.async_shutdown()


def test_image_url_state_hides_the_token():
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.esp32_photoframe.text import (
        mask_image_token,
        unmask_image_token,
    )

    url = "http://ha.local:8123/api/esp32_photoframe/image/s3cr3t-T0ken_x"
    masked = mask_image_token(url)
    assert "s3cr3t" not in masked
    assert masked.startswith("http://ha.local:8123/api/esp32_photoframe/image/<hidden:")
    # Changes with the token, so a new URL still shows as a change
    assert mask_image_token(url.replace("x", "y")) != masked
    # Other URLs are shown as they are
    assert mask_image_token("http://server:9607/image") == "http://server:9607/image"

    # Saving the shown value back, or editing around the hidden token, keeps it
    assert unmask_image_token(masked, url) == url
    moved = masked.replace("ha.local:8123", "10.0.0.2:8123")
    assert unmask_image_token(moved, url) == url.replace("ha.local:8123", "10.0.0.2:8123")
    # A new URL is taken as typed
    assert unmask_image_token("http://server/image", url) == "http://server/image"
    # A hidden token that isn't the current one can't be restored
    try:
        unmask_image_token(masked, "http://ha.local:8123/api/esp32_photoframe/image/other")
    except ServiceValidationError:
        pass
    else:
        raise AssertionError("expected ServiceValidationError")
