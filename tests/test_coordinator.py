"""The coordinator: polling a frame that sleeps most of the time, and writing to it."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe.const import (
    API_BATTERY,
    API_CONFIG,
    API_PROCESSING_SETTINGS,
    API_SYSTEM_INFO,
    CONF_HOST,
    DOMAIN,
)
from custom_components.esp32_photoframe.coordinator import (
    PhotoFrameCoordinator,
    _AuthedSession,
    frame_authorization,
    link_local_mac,
    normalize_address,
)

from .conftest import DEVICE_ID, FRAME


async def _refresh(hass, coordinator):
    await coordinator.async_refresh()
    await hass.async_block_till_done()


# --- Polling ------------------------------------------------------------------


async def test_config_error_keeps_the_last_known_values(hass, frame, setup_frame):
    frame.status[("get", API_CONFIG)] = 500
    frame.battery["battery_level"] = 70

    await _refresh(hass, setup_frame)

    # The battery answered first and is fresh; the config is the cached one
    assert setup_frame.data["battery"]["battery_level"] == 70
    assert setup_frame.data["config"]["rotation_mode"] == "storage"
    assert setup_frame.data["ota"]["current_version"] == "v2.20.1"


async def test_frame_asleep_with_nothing_cached_returns_empty_data(hass, frame, config_entry):
    frame.unreachable.add("*")
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data == {
        "config": {},
        "battery": {},
        "ota": {},
        "sensor": {},
        "processing_settings": {},
    }


async def test_secondary_endpoints_failing_fall_back_to_cache(hass, frame, setup_frame):
    for path in (API_PROCESSING_SETTINGS, "/api/ota/status", "/api/sensor", API_SYSTEM_INFO):
        frame.status[("get", path)] = 500
    frame.processing["exposure"] = 2.0

    await _refresh(hass, setup_frame)

    assert setup_frame.data["processing_settings"]["exposure"] == 1.2
    assert setup_frame.data["ota"]["latest_version"] == "v2.21.0"
    assert setup_frame.data["sensor"]["temperature"] == 21.5

    frame.status.clear()
    frame.unreachable.update({API_PROCESSING_SETTINGS, "/api/ota/status", "/api/sensor"})
    await _refresh(hass, setup_frame)
    assert setup_frame.data["processing_settings"]["exposure"] == 1.2


async def test_device_id_is_learned_from_the_frame(hass, frame, config_entry):
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "device_id": None}
    )
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()

    assert config_entry.data["device_id"] == DEVICE_ID


async def test_invalid_device_id_is_not_taken(hass, frame, config_entry, caplog):
    frame.system_info["device_id"] = "not-a-mac"
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()

    assert config_entry.data["device_id"] == DEVICE_ID
    assert "invalid device_id" in caplog.text


@pytest.mark.parametrize(
    ("board", "manufacturer"),
    [
        ("seeedstudio_reterminal_e1002", "Seeed Studio"),
        ("waveshare_photopainter_73", "Waveshare"),
        ("paperlesspaper_openpaper7", "ESP32 PhotoFrame"),
    ],
)
async def test_board_identity_becomes_the_device_make(
    hass, frame, config_entry, board, manufacturer
):
    frame.system_info["board_name"] = board

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert (device.manufacturer, device.model) == (manufacturer, board)


async def test_board_identity_avoids_the_deprecated_device_lookup(hass, frame, config_entry):
    """Looking a device up by identifiers alone stops working in HA 2027.8."""
    frame.system_info["board_name"] = "seeedstudio_reterminal_e1002"
    with patch.object(
        dr.DeviceRegistry,
        "async_get_device",
        side_effect=AssertionError("deprecated device lookup"),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.manufacturer == "Seeed Studio"


async def test_frame_without_a_board_name_keeps_the_default(hass, frame, config_entry):
    del frame.system_info["board_name"]
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()

    assert coordinator.device_info["manufacturer"] == "Waveshare"
    assert coordinator.device_info["model"] == "ESP32-S3-PhotoPainter"


async def test_entry_without_device_id_is_identified_by_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: FRAME}, entry_id="e1")
    entry.add_to_hass(hass)

    coordinator = PhotoFrameCoordinator(hass, entry)

    assert coordinator.device_info["identifiers"] == {(DOMAIN, "e1")}
    assert coordinator.device_info["name"] == "ESP32-S3-PhotoPainter"


@pytest.mark.parametrize(
    ("system_info", "storage"),
    [
        ({}, True),  # firmware that doesn't say has an SD card
        ({"sdcard_inserted": False}, False),
        ({"sdcard_inserted": False, "has_flash_storage": True}, True),
    ],
)
async def test_has_storage(hass, config_entry, system_info, storage):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator.system_info = system_info

    assert bool(coordinator.has_storage) is storage


# --- Availability -------------------------------------------------------------


async def test_available_only_while_recently_heard(hass, frame, setup_frame):
    assert setup_frame.available

    setup_frame._last_update_time = datetime.now() - timedelta(minutes=3)
    assert not setup_frame.available

    setup_frame._last_update_time = datetime.now()
    setup_frame._device_online = False  # it said it was going to sleep
    assert not setup_frame.available


async def test_availability_loop_polls_an_unavailable_frame(hass, config_entry):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator._availability_check_task.cancel()
    coordinator._availability_check_interval = timedelta(0)
    polled = asyncio.Event()

    async def refresh():
        polled.set()
        raise RuntimeError("still asleep")  # logged, the loop goes on

    with patch.object(coordinator, "async_request_refresh", refresh):
        task = asyncio.create_task(coordinator._availability_check_loop())
        await asyncio.wait_for(polled.wait(), 1)
        task.cancel()
        await task  # the loop ends quietly on cancel

    assert task.done() and not task.cancelled()


async def test_availability_loop_leaves_a_sleeping_frame_alone(hass, config_entry):
    """A frame that said it's going to sleep isn't polled until it says it's back (#11)."""
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator._availability_check_task.cancel()
    coordinator._device_online = False
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    with patch(
        "custom_components.esp32_photoframe.coordinator.asyncio.sleep", fake_sleep
    ), patch.object(coordinator, "async_request_refresh") as refresh:
        await coordinator._availability_check_loop()

    refresh.assert_not_called()


async def test_offline_during_setup_warns_once_per_frame(hass, frame, config_entry, caplog):
    """After an HA restart a sleeping frame is reported once, not on every poll (#11)."""
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator._availability_check_task.cancel()
    frame.unreachable.add("*")

    def levels(text):
        return [r.levelname for r in caplog.records if text in r.message]

    for _ in range(3):
        await _refresh(hass, coordinator)
    assert levels("offline during setup") == ["WARNING", "DEBUG", "DEBUG"]

    frame.unreachable.clear()
    await _refresh(hass, coordinator)
    assert levels("is back online") == ["INFO"]


async def test_any_answer_means_the_frame_is_awake(hass, frame, setup_frame):
    frame.status[("get", API_BATTERY)] = 500

    await setup_frame.async_check_asleep()

    assert not setup_frame.reported_asleep


async def test_a_sleep_check_overtaken_by_a_wake_is_dropped(hass, frame, setup_frame):
    """The frame came back while HA was still waiting on it; the wake wins."""
    frame.unreachable.add("*")
    real_get = setup_frame.session.get

    def get_then_wake(*args, **kwargs):
        setup_frame.mark_online()  # an online notification lands meanwhile
        return real_get(*args, **kwargs)

    with patch.object(setup_frame.session, "get", get_then_wake):
        await setup_frame.async_check_asleep()

    assert not setup_frame.reported_asleep


async def test_a_sleep_check_waits_for_the_frame_to_shut_down(
    hass, frame, setup_frame, monkeypatch
):
    """The frame stays up until HA answers its notice, so asking at once finds it awake."""
    monkeypatch.setattr("custom_components.esp32_photoframe.coordinator._ASLEEP_CHECK_DELAY", 5)
    real_sleep = asyncio.sleep

    async def shut_down(seconds):
        assert seconds == 5
        frame.unreachable.add("*")  # Wi-Fi goes off while HA waits
        await real_sleep(0)

    frame.requests.clear()
    with patch("custom_components.esp32_photoframe.coordinator.asyncio.sleep", shut_down):
        await setup_frame.async_check_asleep()

    assert len(frame.sent("get", API_BATTERY)) == 1
    assert setup_frame.reported_asleep


async def test_sleep_checks_are_rate_limited(hass, frame, setup_frame):
    """A burst of unverified notices reaches the frame once, not once each."""
    frame.unreachable.add("*")
    frame.requests.clear()

    await asyncio.gather(*(setup_frame.async_check_asleep() for _ in range(5)))

    assert len(frame.sent("get", API_BATTERY)) == 1
    assert setup_frame.reported_asleep


async def test_availability_loop_survives_an_error(hass, config_entry, caplog):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator._availability_check_task.cancel()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            raise RuntimeError("clock broke")
        raise asyncio.CancelledError

    with (
        patch("custom_components.esp32_photoframe.coordinator.asyncio.sleep", fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await coordinator._availability_check_loop()

    # Backs off a minute after an unexpected error instead of spinning
    assert sleeps == [60.0, 60]
    assert "Error in availability check loop" in caplog.text


# --- Pending config -----------------------------------------------------------


async def test_pending_changes_survive_a_restart_and_go_out_on_wake(hass, frame, config_entry):
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, "pending_config_changes": {"auto_rotate": False}},
    )
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    assert coordinator.is_key_pending("auto_rotate")
    assert coordinator.has_config_data

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert frame.sent("patch", API_CONFIG) == [{"auto_rotate": False}]
    assert config_entry.data["pending_config_changes"] == {}
    assert not coordinator.is_key_pending("auto_rotate")


async def test_corrupt_pending_changes_are_ignored(hass, config_entry):
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "pending_config_changes": ["junk"]}
    )

    assert not PhotoFrameCoordinator(hass, config_entry).has_config_data


async def test_one_bad_value_does_not_wedge_the_queue(hass, frame, setup_frame, notify):
    await notify("offline")
    frame.unreachable.add("*")
    await setup_frame.async_set_config({"ntp_server": "time.example", "timezone": "garbage"})
    assert frame.sent("patch", API_CONFIG) == []

    frame.unreachable.clear()
    frame.reject["timezone"] = "invalid timezone"
    await notify("online")

    # The batch is refused; retried key by key, the good one lands
    assert frame.sent("patch", API_CONFIG)[0] == {
        "ntp_server": "time.example",
        "timezone": "garbage",
    }
    assert frame.config["ntp_server"] == "time.example"
    assert frame.config["timezone"] == "UTC0"
    assert not setup_frame.is_key_pending("ntp_server")
    assert not setup_frame.is_key_pending("timezone")
    # The refresh after the push shows what the frame really has
    assert setup_frame.data["config"]["timezone"] == "UTC0"


@pytest.mark.parametrize("failure", ["status", "unreachable"])
async def test_failed_push_stays_pending(hass, frame, setup_frame, failure):
    if failure == "status":
        frame.status[("patch", API_CONFIG)] = 503
    else:
        frame.unreachable.add(API_CONFIG)

    assert await setup_frame.async_set_config({"auto_rotate": False})

    assert setup_frame.is_key_pending("auto_rotate")
    assert setup_frame.data["config"]["auto_rotate"] is False


class _Response:
    """Just enough of an aiohttp response for the coordinator's config PATCH."""

    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def json(self, content_type=None):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def test_per_key_retry_keeps_keys_the_frame_could_not_take(hass, frame, setup_frame):
    setup_frame._pending_config_changes = {"a": 1, "b": 2, "c": 3, "d": 4}
    replies = iter(
        [
            _Response(200, {}),  # a: taken
            _Response(503, {}),  # b: frame busy, kept for later
            _Response(400, {"message": "c is bad"}),  # c: refused, dropped
            _Response(400, ValueError("not json")),  # d: refused without a message
        ]
    )

    with patch.object(setup_frame, "session") as fake_session:
        fake_session.patch.side_effect = lambda url, json, timeout: next(replies)
        # "gone" was cleared meanwhile and is not sent
        await setup_frame._push_config_keys_individually(
            {"a": 1, "b": 2, "gone": 0, "c": 3, "d": 4}
        )

    assert [call.kwargs["json"] for call in fake_session.patch.call_args_list] == [
        {"a": 1},
        {"b": 2},
        {"c": 3},
        {"d": 4},
    ]
    assert setup_frame._pending_config_changes == {"b": 2}
    assert setup_frame._last_config_data["a"] == 1
    assert setup_frame._last_rejection == "invalid value for d"
    assert setup_frame.entry.data["pending_config_changes"] == {"b": 2}


async def test_per_key_retry_stops_when_the_frame_goes_away(hass, frame, setup_frame):
    setup_frame._pending_config_changes = {"a": 1, "b": 2}

    with patch.object(setup_frame, "session") as fake_session:
        fake_session.patch.side_effect = aiohttp.ClientConnectionError()
        await setup_frame._push_config_keys_individually({"a": 1, "b": 2})

    assert fake_session.patch.call_count == 1
    assert setup_frame._pending_config_changes == {"a": 1, "b": 2}


async def test_rejection_without_a_message_names_the_key(hass, frame, setup_frame):
    frame.reject["ntp_server"] = ""

    with pytest.raises(HomeAssistantError, match="invalid value for ntp_server"):
        await setup_frame.async_set_config({"ntp_server": "x"})


async def test_push_with_nothing_pending(hass, frame, setup_frame):
    assert await setup_frame.async_push_pending_config()
    assert frame.sent("patch", API_CONFIG) == []


async def test_set_config_before_the_first_refresh(hass, frame, config_entry):
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    assert await coordinator.async_set_config({"auto_rotate": False})

    # Not heard from yet, so only queued
    assert coordinator.is_key_pending("auto_rotate")
    assert frame.requests == []


# --- Processing settings ------------------------------------------------------


async def test_concurrent_processing_writes_both_land(hass, frame, setup_frame):
    await asyncio.gather(
        setup_frame.async_set_processing_settings({"exposure": 1.7}),
        setup_frame.async_set_processing_settings({"saturation": 0.3}),
    )

    assert frame.processing["exposure"] == 1.7
    assert frame.processing["saturation"] == 0.3


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda f: f.unreachable.add("*"), "unreachable"),
        (lambda f: f.status.__setitem__(("post", API_PROCESSING_SETTINGS), 500), "HTTP 500"),
    ],
)
async def test_processing_write_errors(hass, frame, setup_frame, setup, message):
    setup(frame)

    with pytest.raises(HomeAssistantError, match=message):
        await setup_frame.async_set_processing_settings({"exposure": 1.7})

    assert setup_frame.data["processing_settings"]["exposure"] == 1.2


async def test_processing_write_dropped_mid_request(hass, frame, setup_frame):
    with (
        patch.object(
            frame, "_post_api_settings_processing", side_effect=aiohttp.ClientConnectionError()
        ),
        pytest.raises(HomeAssistantError, match="Failed to update processing"),
    ):
        await setup_frame.async_set_processing_settings({"exposure": 1.7})

    assert setup_frame.data["processing_settings"]["exposure"] == 1.2


async def test_poll_does_not_undo_a_write_made_while_it_ran(hass, frame, setup_frame):
    """A settings snapshot fetched before a write landed is discarded."""
    original = setup_frame._fetch_processing_settings

    async def fetch_then_write():
        snapshot = await original()
        # The user's write lands while the poll's response is in flight
        setup_frame._processing_settings_version += 1
        setup_frame._last_processing_settings = {**snapshot, "exposure": 1.9}
        return snapshot

    with patch.object(setup_frame, "_fetch_processing_settings", fetch_then_write):
        await _refresh(hass, setup_frame)

    assert setup_frame.data["processing_settings"]["exposure"] == 1.9


# --- OTA status ---------------------------------------------------------------


async def test_refresh_ota_status_when_the_frame_does_not_answer(hass, frame, setup_frame):
    frame.unreachable.add("/api/ota/status")

    assert await setup_frame.async_refresh_ota_status() == {}
    assert setup_frame.data["ota"]["current_version"] == "v2.20.1"


async def test_refresh_ota_status_when_the_connect_times_out(hass, frame, setup_frame):
    # A sleeping frame on another VLAN: no refusal, just the timeout (#17)
    frame.timing_out.add("/api/ota/status")

    assert await setup_frame.async_refresh_ota_status() == {}
    assert setup_frame.data["ota"]["current_version"] == "v2.20.1"


# --- Saved image --------------------------------------------------------------


async def test_unreadable_saved_image_is_skipped(hass, config_entry, caplog):
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    with patch.object(hass, "async_add_executor_job", side_effect=PermissionError("denied")):
        await coordinator.async_restore_cached_image()

    assert coordinator._cached_image is None
    assert "Could not read the saved image" in caplog.text


async def test_empty_saved_image_is_skipped(hass, config_entry):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    await hass.async_add_executor_job(Path(coordinator._image_cache_path).write_bytes, b"")

    await coordinator.async_restore_cached_image()

    assert coordinator._cached_image is None


# --- Frame addresses ----------------------------------------------------------


async def test_addresses_stored_by_a_development_build_are_read(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "http://frame.local",
            "frame_addresses": {"4": "10.0.0.5", "6": "fe80::1"},
        },
    )
    entry.add_to_hass(hass)

    coordinator = PhotoFrameCoordinator(hass, entry)

    assert coordinator.is_frame_address("10.0.0.5")
    assert coordinator.is_frame_address("fe80::1%eth0")
    assert not coordinator.is_frame_address("10.0.0.6")
    assert not coordinator.is_frame_address(None)


async def test_a_new_lease_forgets_the_old_address(hass, frame, config_entry):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    coordinator._remember_frame_address("10.0.0.9")
    assert coordinator.frame_address == "10.0.0.9"

    frame.system_info.update(ip="192.168.1.77", ip6=["fe80::aabb:ccff:fedd:eeff"])
    await coordinator.async_refresh()

    assert coordinator.frame_address == "192.168.1.77"
    assert not coordinator.is_frame_address("10.0.0.9")
    assert config_entry.data["frame_addresses"] == {
        "reported": ["192.168.1.77", "fe80::aabb:ccff:fedd:eeff"],
        "polled": None,
    }


async def test_firmware_reporting_no_address_keeps_the_known_ones(hass, frame, config_entry):
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, "frame_addresses": {"reported": ["10.0.0.5"]}},
    )
    del frame.system_info["ip"]
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()

    assert coordinator.is_frame_address("10.0.0.5")


@pytest.mark.parametrize(
    ("address", "mac"),
    [
        ("fe80::a8bb:ccff:fedd:eeff", "aabbccddeeff"),
        ("fe80::a8bb:ccff:fedd:eeff%wlan0", "aabbccddeeff"),
        ("fe80::1", None),  # not built from a MAC
        ("2001:db8::a8bb:ccff:fedd:eeff", None),  # not link-local
        ("10.0.0.1", None),
        ("junk", None),
        (None, None),
    ],
)
def test_link_local_mac(address, mac):
    assert link_local_mac(address) == mac


@pytest.mark.parametrize(
    ("address", "normalized"),
    [("::ffff:10.0.0.1", "10.0.0.1"), ("fe80::1%3", "fe80::1"), ("", None), ("host", None)],
)
def test_normalize_address(address, normalized):
    assert normalize_address(address) == normalized


# --- Authenticated session ----------------------------------------------------


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete", "head"])
async def test_every_method_to_the_frame_carries_the_password(hass, aioclient_mock, method):
    aioclient_mock.request(method, f"{FRAME}/x")
    aioclient_mock.request(method, "http://elsewhere/x")
    session = _AuthedSession(async_get_clientsession(hass), frame_authorization("pw"), FRAME)

    async with getattr(session, method)(f"{FRAME}/x"):
        pass
    async with session.request(method, "http://elsewhere/x"):
        pass

    (_, _, _, to_frame), (_, _, _, elsewhere) = aioclient_mock.mock_calls
    assert to_frame["Authorization"] == frame_authorization("pw")
    assert "Authorization" not in (elsewhere or {})
    # Anything else is the shared session's own
    assert session.closed is False


async def test_unchanged_password_keeps_the_session(hass, config_entry):
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    session = coordinator.session

    coordinator.async_apply_entry_password()

    assert coordinator.session is session


async def test_battery_without_the_frame_answering(hass, frame, config_entry):
    frame.unreachable.add(API_BATTERY)
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    assert await coordinator._fetch_battery() == {}
