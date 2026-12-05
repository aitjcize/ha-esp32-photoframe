"""A notification is only believed from the frame's own address.

The notify endpoint can't require auth (the frame can't do HA auth), and the
device_id it names is the frame's MAC, which anyone on the network can learn.
From another address a notification used to take a queued firmware install
(so the real frame never got it) or mark the frame asleep. Now it only makes
Home Assistant poll the frame, which asks the frame itself.
"""

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import CONF_HOST, DOMAIN
from custom_components.esp32_photoframe.coordinator import (
    PhotoFrameCoordinator,
    link_local_mac,
    normalize_address,
)
from custom_components.esp32_photoframe.view import PhotoFrameNotifyView

DEVICE_ID = "907069115790"
CLIENT = "127.0.0.1"  # where the test client's requests come from


def _setup(hass, host, frame_address=None):
    data = {CONF_HOST: host, "device_id": DEVICE_ID}
    if frame_address:
        data["frame_addresses"] = {"reported": [frame_address]}
    entry = MockConfigEntry(domain=DOMAIN, data=data, entry_id="frame1")
    entry.add_to_hass(hass)
    coordinator = PhotoFrameCoordinator(hass, entry)
    coordinator._device_online = False
    coordinator._firmware_install_queued = True
    coordinator.data = {}
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return entry, coordinator


@pytest.fixture
async def notify(hass, hass_client_no_auth):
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


async def test_malformed_device_ids_are_refused(hass, hass_client_no_auth):
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(PhotoFrameNotifyView(hass))
    client = await hass_client_no_auth()
    for device_id in ["x" * 100000, "aa:bb\nfake log line", 12, None]:
        response = await client.post(
            "/api/esp32_photoframe/notify", json={"device_id": device_id, "state": "online"}
        )
        assert response.status == 400


async def test_another_address_only_prompts_a_poll(hass, notify):
    _, coordinator = _setup(hass, "http://192.168.1.50", frame_address="192.168.1.50")
    with patch.object(coordinator, "async_request_refresh") as refresh, patch.object(
        coordinator, "async_push_pending_config"
    ) as push:
        reply = await notify("online")
        assert "install_update" not in reply
        assert "rotate" in reply  # the frame still gets its answer
        assert coordinator.firmware_install_queued
        assert not coordinator._device_online
        refresh.assert_called()
        push.assert_not_called()

    # "Going to sleep" isn't taken on its word either; HA checks the frame
    coordinator._device_online = True
    with patch.object(coordinator, "async_check_asleep") as check:
        await notify("offline")
        assert coordinator._device_online
        check.assert_called_once()


async def test_the_address_the_frame_answered_from_is_believed(hass, notify):
    # Configured by name, so only the polled address identifies it
    _, coordinator = _setup(hass, "http://frame.local", frame_address=CLIENT)
    with patch.object(coordinator, "async_request_refresh"), patch.object(
        coordinator, "async_push_pending_config"
    ):
        assert (await notify("online"))["install_update"] is True
        assert coordinator._device_online
        await notify("offline")
        assert not coordinator._device_online


async def test_a_host_configured_by_ip_is_believed_before_any_poll(hass, notify):
    _, coordinator = _setup(hass, f"http://{CLIENT}")
    with patch.object(coordinator, "async_request_refresh"), patch.object(
        coordinator, "async_push_pending_config"
    ):
        assert (await notify("online"))["install_update"] is True


def _response(peer):
    response = MagicMock()
    response.connection.transport.get_extra_info.return_value = peer
    return response


async def test_a_poll_learns_and_keeps_the_frame_address(hass):
    entry, coordinator = _setup(hass, "http://frame.local")
    assert not coordinator.is_frame_address("192.168.1.77")

    coordinator._record_frame_address(_response(("192.168.1.77", 80)))
    assert coordinator.is_frame_address("192.168.1.77")
    assert entry.data["frame_addresses"]["polled"] == "192.168.1.77"  # survives a restart

    # A new DHCP lease: the next poll moves it, and the old address is no
    # longer believed
    coordinator._record_frame_address(_response(("192.168.1.78", 80)))
    assert coordinator.is_frame_address("192.168.1.78")
    assert not coordinator.is_frame_address("192.168.1.77")

    # A response without a connection (aiohttp released it) changes nothing
    response = MagicMock()
    response.connection = None
    coordinator._record_frame_address(response)
    assert entry.data["frame_addresses"]["polled"] == "192.168.1.78"


async def test_the_addresses_the_frame_reports_are_believed(hass):
    # Polled over IPv4, while the frame may notify over IPv4 or any of its
    # IPv6 addresses (link-local, ULA, global): all come from system-info
    entry, coordinator = _setup(hass, "http://frame.local")
    coordinator._record_frame_address(_response(("192.168.1.77", 80)))
    coordinator._remember_reported_addresses(
        {
            "ip": "192.168.1.77",
            "ip6": ["fe80:0000:0000:0000:9270:69ff:fe11:5790", "fdb6:1af3:9acd:d71c::5"],
        }
    )
    assert coordinator.is_frame_address("fdb6:1af3:9acd:d71c::5")
    assert coordinator.is_frame_address("fe80::9270:69ff:fe11:5790")
    # A new report replaces the old one: a dropped address is no longer believed
    coordinator._remember_reported_addresses({"ip": "192.168.1.80", "ip6": ["not an address"]})
    assert coordinator.is_frame_address("192.168.1.80")
    assert not coordinator.is_frame_address("fdb6:1af3:9acd:d71c::5")
    assert entry.data["frame_addresses"]["reported"] == ["192.168.1.80"]
    # The address polled before the frame moved isn't believed either
    assert not coordinator.is_frame_address("192.168.1.77")
    # Firmware that reports nothing leaves them as they were
    coordinator._remember_reported_addresses({})
    assert coordinator.is_frame_address("192.168.1.80")


def test_addresses_compare_in_canonical_form():
    assert normalize_address("::ffff:192.168.1.5") == "192.168.1.5"
    assert normalize_address("fe80::1%eth0") == "fe80::1"
    assert normalize_address("frame.local") is None
    assert normalize_address(None) is None


async def test_the_link_local_address_built_from_the_frame_mac_is_believed(hass):
    _, coordinator = _setup(hass, "http://frame.local", frame_address="192.168.0.125")
    # Seen on a reTerminal: MAC 90:70:69:11:57:90
    assert link_local_mac("fe80::9270:69ff:fe11:5790") == DEVICE_ID
    assert coordinator.is_frame_address("fe80::9270:69ff:fe11:5790%en0")
    # Another host's link-local address, and a global one with the same suffix
    assert not coordinator.is_frame_address("fe80::c8b:8cf0:1df9:c841")
    assert not coordinator.is_frame_address("2001:db8::9270:69ff:fe11:5790")
    assert link_local_mac("192.168.0.125") is None
