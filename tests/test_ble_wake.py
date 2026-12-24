"""The wake button targets a separate Bluetooth module, even while the frame sleeps."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import voluptuous as vol
from bleak.exc import BleakError
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError

from custom_components.esp32_photoframe import ble_wake, services
from custom_components.esp32_photoframe.const import DOMAIN

BUTTON = "button.frame_wake_via_bluetooth"
MAC = "AA:BB:CC:DD:EE:01"
SERVICE = "0000f000-0000-1000-8000-00805f9b34fb"
CHAR = SimpleNamespace(uuid="0000f001-0000-1000-8000-00805f9b34fb", properties=["write"])
ON = call.write_gatt_char(CHAR, b"\x01", response=True)
OFF = call.write_gatt_char(CHAR, b"\x00", response=True)


async def _press(hass):
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)


@pytest.fixture
def bluetooth(hass, monkeypatch):
    """HA only needs the Bluetooth integration when the user presses Wake."""
    hass.config.components.add("bluetooth")
    module = ModuleType("homeassistant.components.bluetooth")
    module.async_ble_device_from_address = Mock()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with patch("bleak_retry_connector.establish_connection") as connect, patch(
        "bleak.BleakClient"
    ) as client:
        module.connect = connect
        module.client = connect.return_value
        module.link = client
        module.link.return_value = module.client
        module.service = Mock()
        module.service.get_characteristic.return_value = CHAR
        module.client.services = Mock(
            name="services", get_service=Mock(return_value=module.service)
        )
        yield module


@pytest.fixture
async def capable(hass, frame, setup_frame):
    assert hass.states.get(BUTTON) is None
    # Config has settings for a wired module too, but they aren't for clients
    frame.config.update(bt_wake_enabled=True, bt_wake_mac="AA:AA:AA:AA:AA:AA", bt_wake_mode="link")
    frame.system_info["bt_wake"] = {"mac": MAC}
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON).state != STATE_UNAVAILABLE
    return setup_frame


async def test_wake_after_reload_while_asleep(hass, frame, config_entry, capable, bluetooth):
    frame.unreachable.add("*")
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON).state != STATE_UNAVAILABLE
    assert hass.states.get("button.frame_rotate_image").state == STATE_UNAVAILABLE
    bluetooth.connect.assert_not_awaited()
    frame.requests.clear()

    await _press(hass)

    assert not frame.requests
    bluetooth.async_ble_device_from_address.assert_called_once_with(hass, MAC, connectable=True)
    assert (
        bluetooth.connect.await_args.args[1] is bluetooth.async_ble_device_from_address.return_value
    )
    bluetooth.client.services.get_service.assert_called_once_with(SERVICE)
    bluetooth.service.get_characteristic.assert_called_once_with(CHAR.uuid)
    assert bluetooth.client.method_calls == [ON, OFF, call.disconnect()]


async def test_link_wake_after_reload_while_asleep(hass, frame, config_entry, capable, bluetooth):
    frame.system_info["bt_wake"]["mode"] = "link"
    frame.ota["channel"] = "stable"
    await capable.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("button.frame_check_for_firmware_updates") is not None
    frame.unreachable.add("*")
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON).state != STATE_UNAVAILABLE
    bluetooth.connect.assert_not_awaited()
    frame.requests.clear()

    await _press(hass)

    assert not frame.requests
    bluetooth.async_ble_device_from_address.assert_called_once_with(hass, MAC, connectable=True)
    bluetooth.connect.assert_not_awaited()
    bluetooth.link.assert_called_once_with(bluetooth.async_ble_device_from_address.return_value)
    bluetooth.client.services.get_service.assert_not_called()
    assert bluetooth.client.method_calls == [call.connect(), call.disconnect()]


async def test_transient_link_failure_never_retries(hass, bluetooth):
    # A transient discovery failure can happen after LINK has already risen.
    client = bluetooth.client
    client.connect.side_effect = [BleakError("ESP_GATT_CONN_TERMINATE_PEER_USER"), None]
    with pytest.raises(HomeAssistantError, match="ESP_GATT_CONN_TERMINATE_PEER_USER"):
        await ble_wake.async_ble_wake(hass, MAC, "link")
    bluetooth.connect.assert_not_awaited()
    assert client.method_calls == [call.connect(), call.disconnect()]


async def test_refresh_switches_between_link_and_pulse(hass, frame, capable, bluetooth):
    frame.system_info["bt_wake"]["mode"] = "link"
    await capable.async_refresh()
    await _press(hass)
    frame.system_info["bt_wake"]["mode"] = "pulse"
    await capable.async_refresh()
    await _press(hass)
    assert bluetooth.client.method_calls == [
        call.connect(),
        call.disconnect(),
        ON,
        OFF,
        call.disconnect(),
    ]


async def test_cancelled_link_wake_disconnects_without_writing(hass, bluetooth):
    client = bluetooth.client
    with patch.object(ble_wake.asyncio, "sleep", side_effect=asyncio.CancelledError) as delay:
        client.attach_mock(delay, "sleep")
        with pytest.raises(asyncio.CancelledError):
            await ble_wake.async_ble_wake(hass, MAC, "link")
    assert client.method_calls == [call.connect(), call.sleep(0.2), call.disconnect()]
    client.services.get_service.assert_not_called()


async def test_unknown_mode_never_connects(hass, bluetooth):
    with pytest.raises(HomeAssistantError, match="wake mode"):
        await ble_wake.async_ble_wake(hass, MAC, "unknown")
    bluetooth.connect.assert_not_awaited()
    bluetooth.link.assert_not_called()


async def test_fresh_answer_replaces_the_target(hass, frame, capable, bluetooth):
    frame.system_info["bt_wake"]["mac"] = "aa:bb:cc:dd:ee:02"
    await capable.async_refresh()
    await _press(hass)
    bluetooth.async_ble_device_from_address.assert_called_once_with(
        hass, "AA:BB:CC:DD:EE:02", connectable=True
    )


@pytest.mark.parametrize("gone", [None, True, {"mac": ""}])
async def test_button_goes_when_the_frame_cannot_be_woken(hass, frame, capable, gone):
    frame.system_info["bt_wake"] = gone
    await capable.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON) is None


async def test_config_alone_offers_no_button(hass, frame, setup_frame):
    frame.config.update(bt_wake_pins=[0], bt_wake_enabled=True, bt_wake_gpio=0, bt_wake_mac=MAC)
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON) is None


@pytest.mark.parametrize("unread", [None, "aa:bb:cc:dd:ee:zz", "00:00:00:00:00:00"])
async def test_keeps_the_address_when_the_frame_could_not_read_it(
    hass, frame, capable, bluetooth, unread
):
    frame.system_info["bt_wake"]["mac"] = unread
    await capable.async_refresh()
    await _press(hass)
    bluetooth.async_ble_device_from_address.assert_called_once_with(hass, MAC, connectable=True)


@pytest.mark.parametrize("mac", [None, "nope", "FF:FF:FF:FF:FF:FF"])
async def test_no_button_until_an_address_is_known(hass, frame, setup_frame, mac):
    frame.system_info["bt_wake"] = {"mac": mac}
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BUTTON) is None


@pytest.mark.parametrize("mode", [None, "unknown", "", ["link"]])
async def test_unknown_mode_cannot_be_pressed(hass, frame, capable, mode, bluetooth):
    frame.system_info["bt_wake"]["mode"] = mode
    await capable.async_refresh()
    assert hass.states.get(BUTTON).state == STATE_UNAVAILABLE
    bluetooth.connect.assert_not_awaited()
    bluetooth.link.assert_not_called()


async def test_bluetooth_optional(hass, capable):
    with pytest.raises(HomeAssistantError, match="Bluetooth integration"):
        await _press(hass)


async def test_no_connectable_proxy(hass, capable, bluetooth):
    bluetooth.async_ble_device_from_address.return_value = None
    with pytest.raises(HomeAssistantError, match="connectable"):
        await _press(hass)
    bluetooth.connect.assert_not_awaited()


async def test_connection_failed(hass, capable, bluetooth):
    bluetooth.connect.side_effect = TimeoutError("no reply")
    with pytest.raises(HomeAssistantError, match="no reply"):
        await _press(hass)


async def test_cancelled_press_releases_before_disconnect(hass, capable, bluetooth):
    started = asyncio.Event()

    async def press_or_release(char, data, response):
        if data == b"\x01":
            started.set()
            await asyncio.Future()

    bluetooth.client.write_gatt_char.side_effect = press_or_release
    wake = asyncio.create_task(ble_wake.async_ble_wake(hass, MAC))
    await asyncio.wait_for(started.wait(), 1)
    wake.cancel()
    with pytest.raises(asyncio.CancelledError):
        await wake
    assert bluetooth.client.method_calls == [ON, OFF, call.disconnect()]


@pytest.mark.parametrize(
    ("writes", "expected"),
    [
        ([OSError("write failed"), None], [ON, OFF]),
        ([None, TimeoutError("write failed"), None], [ON, OFF, OFF]),
    ],
)
async def test_write_failure_still_releases(hass, capable, bluetooth, writes, expected):
    bluetooth.client.write_gatt_char.side_effect = writes
    with pytest.raises(HomeAssistantError, match="write failed"):
        await _press(hass)
    assert bluetooth.client.method_calls == [*expected, call.disconnect()]


async def test_pulse_prefers_acknowledged_writes(bluetooth):
    char = SimpleNamespace(properties=["write", "write-without-response"])
    bluetooth.service.get_characteristic.return_value = char
    client = bluetooth.client
    with patch.object(ble_wake.asyncio, "sleep") as delay:
        await ble_wake._pulse(client)
    delay.assert_awaited_once_with(0.1)
    assert client.method_calls == [
        call.write_gatt_char(char, b"\x01", response=True),
        call.write_gatt_char(char, b"\x00", response=True),
    ]


@pytest.mark.parametrize("missing", ["service", "characteristic", "write"])
async def test_wrong_peripheral(hass, capable, bluetooth, missing):
    if missing == "service":
        bluetooth.client.services.get_service.return_value = None
    elif missing == "characteristic":
        bluetooth.service.get_characteristic.return_value = None
    else:
        bluetooth.service.get_characteristic.return_value = SimpleNamespace(properties=["read"])
    with pytest.raises(HomeAssistantError, match="characteristic"):
        await _press(hass)
    assert bluetooth.client.method_calls == [call.disconnect()]


async def test_concurrent_presses_do_not_overlap(hass, capable, bluetooth):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def connect(*args, **kwargs):
        started.set()
        await finish.wait()
        return bluetooth.client

    bluetooth.connect.side_effect = connect
    first = asyncio.create_task(_press(hass))
    await asyncio.wait_for(started.wait(), 1)
    try:
        with pytest.raises(HomeAssistantError, match="already in progress"):
            await asyncio.wait_for(_press(hass), 1)
    finally:
        finish.set()
        await first
    assert bluetooth.client.method_calls == [ON, OFF, call.disconnect()]


@pytest.mark.parametrize("retry", [False, True])
async def test_unacknowledged_release_drains_before_disconnect(hass, bluetooth, retry):
    char = SimpleNamespace(properties=["write-without-response"])
    bluetooth.service.get_characteristic.return_value = char
    client = bluetooth.client
    if retry:
        client.write_gatt_char.side_effect = [None, OSError("release failed"), None]
    with patch.object(ble_wake.asyncio, "sleep") as delay:
        client.attach_mock(delay, "sleep")
        if retry:
            with pytest.raises(HomeAssistantError, match="release failed"):
                await ble_wake.async_ble_wake(hass, MAC)
        else:
            await ble_wake.async_ble_wake(hass, MAC)
    release = call.write_gatt_char(char, b"\x00", response=False)
    assert client.method_calls == [
        call.write_gatt_char(char, b"\x01", response=False),
        call.sleep(0.1),
        *([release] if retry else []),
        release,
        call.sleep(0.1),
        call.disconnect(),
    ]


async def _wake_service(hass, mac=MAC, mode="link", answer=True):
    return await hass.services.async_call(
        DOMAIN, "wake", {"mac": mac, "mode": mode}, blocking=True, return_response=answer
    )


async def test_service_wakes_any_module(hass, setup_frame, bluetooth):
    assert await _wake_service(hass, "aa:bb:cc:dd:ee:09") == {"status": "sent"}
    bluetooth.async_ble_device_from_address.assert_called_once_with(
        hass, "AA:BB:CC:DD:EE:09", connectable=True
    )
    assert bluetooth.client.method_calls == [call.connect(), call.disconnect()]
    assert await _wake_service(hass, mode="pulse", answer=False) is None
    assert bluetooth.client.method_calls[2:] == [ON, OFF, call.disconnect()]


async def test_service_tells_unsent_wakes_from_failed_ones(hass, setup_frame, bluetooth):
    bluetooth.async_ble_device_from_address.return_value = None
    answer = await _wake_service(hass)
    assert answer["status"] == "unreachable" and "out of range" in answer["error"]
    with pytest.raises(HomeAssistantError, match="out of range"):
        await _wake_service(hass, answer=False)

    bluetooth.async_ble_device_from_address.return_value = Mock()
    bluetooth.client.connect.side_effect = BleakError("dropped")
    answer = await _wake_service(hass)
    assert answer["status"] == "failed" and "dropped" in answer["error"]


async def test_service_without_bluetooth_is_unreachable(hass, setup_frame):
    assert (await _wake_service(hass))["status"] == "unreachable"


async def test_service_is_busy_while_the_button_wakes(hass, capable, bluetooth):
    started, finish = asyncio.Event(), asyncio.Event()

    async def connect(*args, **kwargs):
        started.set()
        await finish.wait()
        return bluetooth.client

    bluetooth.connect.side_effect = connect
    pressed = asyncio.create_task(_press(hass))
    await asyncio.wait_for(started.wait(), 1)
    try:
        assert (await _wake_service(hass))["status"] == "busy"
    finally:
        finish.set()
        await pressed
    assert (await _wake_service(hass))["status"] == "sent"


async def test_service_answers_in_time_and_disconnects(hass, setup_frame, bluetooth):
    async def never():
        await asyncio.Future()

    bluetooth.client.connect.side_effect = never
    with patch.object(services, "WAKE_TIMEOUT", 0.05):
        answer = await _wake_service(hass)
    assert answer == {"status": "failed", "error": "Bluetooth wake timed out"}
    assert bluetooth.client.method_calls == [call.connect(), call.disconnect()]


@pytest.mark.parametrize("data", [{"mac": "nope"}, {"mode": "press"}])
async def test_service_refuses_a_bad_target(hass, setup_frame, bluetooth, data):
    with pytest.raises(vol.Invalid):
        await _wake_service(hass, **data)
    bluetooth.link.assert_not_called()
