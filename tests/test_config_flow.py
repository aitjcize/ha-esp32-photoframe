"""Adding a frame: the user step, its error paths, and the options flow."""

from unittest.mock import patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.network import NoURLAvailableError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import (
    API_SYSTEM_INFO,
    CONF_HA_URL,
    CONF_IMAGE_LOCAL_ONLY,
    DOMAIN,
)
from custom_components.esp32_photoframe.coordinator import frame_authorization

from .conftest import DEVICE_ID, FRAME

HA_URL = "http://192.168.1.10:8123"


@pytest.fixture(autouse=True)
def ha_url(hass):
    """The address Home Assistant tells the frame to reach it at."""
    hass.config.internal_url = HA_URL


@pytest.fixture
async def no_setup(hass):
    """Create the entry without setting the integration up (or tearing it down)."""
    with (
        patch(
            "custom_components.esp32_photoframe.async_setup_entry", return_value=True
        ) as setup_entry,
        patch("custom_components.esp32_photoframe.async_unload_entry", return_value=True),
    ):
        yield setup_entry
        # Unload while the patch still holds; hass's own teardown would run the
        # real async_unload_entry on an entry that was never set up.
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)


async def _start(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def _submit(hass, user_input):
    result = await _start(hass)
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def test_user_form_suggests_photoframe_local(hass):
    result = await _start(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    host_key = next(k for k in result["data_schema"].schema if k == CONF_HOST)
    assert host_key.description == {"suggested_value": "photoframe.local"}


async def test_user_step_creates_the_entry_after_confirmation(hass, frame, no_setup):
    result = await _submit(hass, {CONF_HOST: "192.168.1.50"})

    # The frame answered: confirm, naming the device it reported
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {"device_name": "Frame"}
    # The frame was told where Home Assistant is, without a password
    assert frame.sent("post", "/api/config") == [{"ha_url": HA_URL}]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "PhotoFrame (Frame)"
    assert result["data"] == {
        CONF_HOST: FRAME,  # http:// added
        CONF_HA_URL: HA_URL,
        "device_name": "Frame",
        "device_id": DEVICE_ID,
        CONF_PASSWORD: "",
    }
    assert result["result"].unique_id == FRAME
    assert len(no_setup.mock_calls) == 1


async def test_password_is_sent_and_stored(hass, aioclient_mock, frame, no_setup):
    result = await _submit(hass, {CONF_HOST: FRAME, CONF_PASSWORD: "s3cret"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["data"][CONF_PASSWORD] == "s3cret"
    sent = {
        (method.lower(), url.path): headers for method, url, _, headers in aioclient_mock.mock_calls
    }
    # Both the probe and the HA URL write carry it
    assert set(sent) == {("get", API_SYSTEM_INFO), ("post", "/api/config")}
    for path, headers in sent.items():
        assert headers["Authorization"] == frame_authorization("s3cret"), path


async def test_no_password_sends_no_authorization(hass, aioclient_mock, frame, no_setup):
    await _submit(hass, {CONF_HOST: FRAME})

    assert len(aioclient_mock.mock_calls) == 2
    for _, url, _, headers in aioclient_mock.mock_calls:
        assert "Authorization" not in (headers or {}), url


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, "invalid_auth"), (500, "cannot_connect"), (404, "cannot_connect")],
)
async def test_frame_refusing_system_info_shows_an_error(hass, frame, status, error):
    frame.status[("get", API_SYSTEM_INFO)] = status

    result = await _submit(hass, {CONF_HOST: FRAME, CONF_PASSWORD: "wrong"})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}
    # The form keeps what the user typed
    host_key = next(k for k in result["data_schema"].schema if k == CONF_HOST)
    assert host_key.description == {"suggested_value": FRAME}


async def test_unreachable_frame_cannot_connect(hass, frame):
    frame.unreachable.add("*")

    result = await _submit(hass, {CONF_HOST: FRAME})

    assert result["errors"] == {"base": "cannot_connect"}


async def test_garbage_reply_cannot_connect(hass, aioclient_mock):
    aioclient_mock.get(f"{FRAME}{API_SYSTEM_INFO}", text="<html>not json</html>")

    result = await _submit(hass, {CONF_HOST: FRAME})

    assert result["errors"] == {"base": "cannot_connect"}


async def test_no_known_home_assistant_url_is_an_unknown_error(hass, frame):
    with patch(
        "custom_components.esp32_photoframe.config_flow.get_url",
        side_effect=NoURLAvailableError,
    ):
        result = await _submit(hass, {CONF_HOST: FRAME})

    assert result["errors"] == {"base": "unknown"}
    assert frame.requests == []


async def test_duplicate_device_name_is_refused(hass, frame):
    MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "http://192.168.1.99", "device_name": "Frame"}
    ).add_to_hass(hass)

    result = await _submit(hass, {CONF_HOST: FRAME})

    assert result["errors"] == {"base": "duplicate_device_name"}
    assert frame.sent("post", "/api/config") == []


async def test_same_host_twice_aborts(hass, frame, no_setup):
    MockConfigEntry(
        domain=DOMAIN, unique_id=FRAME, data={CONF_HOST: FRAME, "device_name": "Old name"}
    ).add_to_hass(hass)

    result = await _submit(hass, {CONF_HOST: FRAME})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 500},
        {"exc": aiohttp.ClientConnectionError()},
    ],
)
async def test_frame_failing_to_save_the_ha_url_still_adds_it(
    hass, aioclient_mock, no_setup, failure
):
    aioclient_mock.get(
        f"{FRAME}{API_SYSTEM_INFO}", json={"device_name": "Frame", "device_id": DEVICE_ID}
    )
    aioclient_mock.post(f"{FRAME}/api/config", **failure)

    result = await _submit(hass, {CONF_HOST: FRAME})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_frame_without_a_name_is_titled_by_host(hass, aioclient_mock, no_setup):
    aioclient_mock.get(f"{FRAME}{API_SYSTEM_INFO}", json={"device_id": DEVICE_ID})
    aioclient_mock.post(f"{FRAME}/api/config", json={})

    result = await _submit(hass, {CONF_HOST: FRAME})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    # system-info without device_name falls back to a generic name
    assert result["title"] == "PhotoFrame (ESP32-PhotoFrame)"


async def test_options_flow_keeps_entity_written_options(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: FRAME, CONF_PASSWORD: "old"},
        options={"media_entity_id": "camera.front", "use_ha_images": True},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    schema = {str(k): k for k in result["data_schema"].schema}
    # The current password is suggested, not a default, so it can be cleared
    assert schema[CONF_PASSWORD].description == {"suggested_value": "old"}
    assert schema[CONF_IMAGE_LOCAL_ONLY].default() is True

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_IMAGE_LOCAL_ONLY: False}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "media_entity_id": "camera.front",
        "use_ha_images": True,
        CONF_PASSWORD: "",  # cleared
        CONF_IMAGE_LOCAL_ONLY: False,
    }


async def test_options_flow_suggests_the_options_password_over_setup(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: FRAME, CONF_PASSWORD: "setup"},
        options={CONF_PASSWORD: "changed", CONF_IMAGE_LOCAL_ONLY: False},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    schema = {str(k): k for k in result["data_schema"].schema}
    assert schema[CONF_PASSWORD].description == {"suggested_value": "changed"}
    assert schema[CONF_IMAGE_LOCAL_ONLY].default() is False
