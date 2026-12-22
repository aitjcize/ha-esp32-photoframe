"""Shared fixtures: load the custom integration from this checkout.

``FakeFrame`` stands in for a frame's HTTP API on top of HA's aiohttp client
mock: it answers every endpoint the integration calls from its own state,
applies writes to that state, and records what was sent, so a test can set up
the whole integration and check what reached the frame. No test talks to a
real frame.
"""

from __future__ import annotations

import asyncio
import re
from http import HTTPStatus
from unittest.mock import PropertyMock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.esp32_photoframe.const import CONF_HOST, DOMAIN

FRAME = "http://192.168.1.50"
DEVICE_ID = "aabbccddeeff"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant's test harness find custom_components/."""
    yield


@pytest.fixture(autouse=True)
def no_asleep_check_delay(monkeypatch):
    """Sleep checks don't wait out the frame's shutdown in tests."""
    monkeypatch.setattr("custom_components.esp32_photoframe.coordinator._ASLEEP_CHECK_DELAY", 0)


@pytest.fixture
def enable_all_entities():
    """Register the entities that are disabled by default as enabled."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


class FakeFrame:
    """A frame's HTTP API, answering from (and writing to) its own state."""

    def __init__(self, aioclient_mock: AiohttpClientMocker, host: str = FRAME) -> None:
        self.host = host
        self.system_info = {
            "device_id": DEVICE_ID,
            "device_name": "Frame",
            "board_name": "waveshare_photopainter_73",
            # Where the test client's requests come from, so a notification
            # posted by a test is believed as the frame's own
            "ip": "127.0.0.1",
            "sdcard_inserted": True,
        }
        self.config = {
            "auto_rotate": True,
            "deep_sleep_enabled": False,
            "rotation_mode": "storage",
            "display_orientation": "portrait",
            "image_url": "http://images.example/photo.jpg",
            "ha_url": "http://192.168.1.10:8123",
            "timezone": "UTC0",
            "ntp_server": "pool.ntp.org",
            "rotate_cron": ["0 */6 *"],
            "auto_update": False,
        }
        self.battery = {
            "battery_level": 87,
            "battery_voltage": 4012,
            "charging": True,
            "usb_connected": True,
            "battery_connected": True,
        }
        self.sensor = {"status": "ok", "temperature": 21.5, "humidity": 40.2}
        self.processing = {
            "exposure": 1.2,
            "saturation": 1.0,
            "scaleMode": "cover",
            "compressDynamicRange": True,
        }
        self.ota = {
            "current_version": "v2.20.1",
            "latest_version": "v2.21.0",
            "state": "update_available",
            "progress_percent": 0,
            "error_message": "",
        }
        self.ota_check = {"status": "success", "update_available": True}
        self.image = b"\xff\xd8first-image"
        # (method, path) -> HTTP status to answer with instead of the default
        self.status: dict[tuple[str, str], int] = {}
        # (method, path) -> raw body to answer with (HTTP 200) instead
        self.body: dict[tuple[str, str], str] = {}
        # Config keys the frame refuses (HTTP 400), with its message
        self.reject: dict[str, str] = {}
        # Cron rules the frame refuses inside a rotate_schedules write
        self.bad_rules: set[str] = set()
        # Seconds each next PATCH takes to answer, oldest first
        self.patch_delays: list[float] = []
        # Paths that fail as if the frame were off the network ("*" for all)
        self.unreachable: set[str] = set()
        # Paths whose connect hangs until the client's timeout ("*" for all)
        self.timing_out: set[str] = set()
        self.requests: list[tuple[str, str, object]] = []
        pattern = re.compile("^" + re.escape(host) + "/")
        for method in ("get", "post", "patch", "put"):
            aioclient_mock.request(method, pattern, side_effect=self._handle)

    def sent(self, method: str, path: str) -> list[object]:
        """The bodies sent to ``path`` with ``method``, oldest first."""
        return [body for m, p, body in self.requests if m == method and p == path]

    def _reply(self, method, url, status=HTTPStatus.OK, json=None, content=None, text=None):
        return AiohttpClientMockResponse(
            method, url, status=status, json=json, response=content, text=text
        )

    async def _handle(self, method, url, data):
        method = method.lower()
        path = url.path
        self.requests.append((method, path, data))
        if method == "patch" and self.patch_delays:
            await asyncio.sleep(self.patch_delays.pop(0))
        if "*" in self.unreachable or path in self.unreachable:
            return AiohttpClientMockResponse(
                method, url, exc=aiohttp.ClientConnectionError("frame is asleep")
            )
        if "*" in self.timing_out or path in self.timing_out:
            return AiohttpClientMockResponse(method, url, exc=TimeoutError())
        if (status := self.status.get((method, path))) is not None:
            return self._reply(method, url, status=status, json={"message": f"HTTP {status}"})
        if (body := self.body.get((method, path))) is not None:
            return self._reply(method, url, text=body)
        handler = getattr(self, f"_{method}_{path.strip('/').replace('/', '_').replace('-', '_')}")
        return handler(method, url, data)

    def _get_api_system_info(self, method, url, data):
        return self._reply(method, url, json=self.system_info)

    def _get_api_config(self, method, url, data):
        return self._reply(method, url, json=self.config)

    def _patch_api_config(self, method, url, data):
        rejected = [key for key in data if key in self.reject]
        if rejected:
            return self._reply(method, url, status=400, json={"message": self.reject[rejected[0]]})
        if any(r in self.bad_rules for s in data.get("rotate_schedules", []) for r in s["cron"]):
            return self._reply(method, url, status=400, json={"message": "invalid cron rule"})
        if "rotate_schedules" in self.config:
            self._apply_schedules(data)
        else:
            self.config.update(data)
        return self._reply(method, url, json={"status": "success"})

    _OLDER_KEYS = {"rotation_mode": "source", "image_url": "url", "rotate_cron": "cron"}

    def _apply_schedules(self, data):
        """A write as firmware with rotate_schedules (#180) applies it."""
        schedules = self.config["rotate_schedules"]
        if "rotate_schedules" in data:
            # The whole set; fields an entry leaves out keep the frame's value
            by_id = {s["id"]: s for s in schedules}
            schedules = [{**by_id.get(s["id"], {}), **s} for s in data["rotate_schedules"]]
        else:
            # The older keys alone set every schedule
            older = {self._OLDER_KEYS[k]: v for k, v in data.items() if k in self._OLDER_KEYS}
            schedules = [{**s, **older} for s in schedules]
        self.config.update(
            {k: v for k, v in data.items() if k not in self._OLDER_KEYS and k != "rotate_schedules"}
        )
        self.config["rotate_schedules"] = schedules
        self.config["rotation_mode"] = schedules[0]["source"]
        self.config["image_url"] = schedules[0]["url"]
        self.config["access_token"] = schedules[0]["access_token"]
        self.config["rotate_cron"] = [rule for s in schedules for rule in s["cron"]]

    def _post_api_config(self, method, url, data):
        self.config.update(data)
        return self._reply(method, url, json={"status": "success"})

    def _get_api_battery(self, method, url, data):
        return self._reply(method, url, json=self.battery)

    def _get_api_sensor(self, method, url, data):
        return self._reply(method, url, json=self.sensor)

    def _get_api_settings_processing(self, method, url, data):
        return self._reply(method, url, json=self.processing)

    def _post_api_settings_processing(self, method, url, data):
        self.processing = dict(data)
        return self._reply(method, url, json={"status": "success"})

    def _get_api_ota_status(self, method, url, data):
        return self._reply(method, url, json=self.ota)

    def _put_api_ota_channel(self, method, url, data):
        if self.ota["channel"] != data["channel"]:
            self.ota.update(channel=data["channel"], latest_version="", state="idle")
        return self._reply(method, url, json={"status": "success"})

    def _post_api_ota_check(self, method, url, data):
        return self._reply(method, url, json=self.ota_check)

    def _post_api_ota_update(self, method, url, data):
        self.ota = {**self.ota, "state": "downloading", "progress_percent": 1}
        return self._reply(method, url, json={"status": "success"})

    def _get_api_current_image(self, method, url, data):
        if self.image is None:
            return self._reply(method, url, status=404)
        return self._reply(method, url, content=self.image)

    def _post_api_display_image(self, method, url, data):
        self.image = data
        return self._reply(method, url, json={"status": "success"})

    def _post_api_rotate(self, method, url, data):
        return self._reply(method, url, text="rotated")

    def _post_api_sleep(self, method, url, data):
        return self._reply(method, url, text="sleeping")


@pytest.fixture
def frame(aioclient_mock) -> FakeFrame:
    """A fake, awake frame at FRAME."""
    return FakeFrame(aioclient_mock)


@pytest.fixture
def config_entry(hass, tmp_path) -> MockConfigEntry:
    """A configured frame (not yet set up).

    Home Assistant's config directory moves to a temporary one, so the image
    the coordinator saves between sessions lands there.
    """
    hass.config.config_dir = str(tmp_path)
    (tmp_path / ".storage").mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PhotoFrame (Frame)",
        data={CONF_HOST: FRAME, "device_name": "Frame", "device_id": DEVICE_ID},
        entry_id="frame1",
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_frame(hass, frame, config_entry):
    """The integration set up against the fake frame; yields the coordinator."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield hass.data[DOMAIN][config_entry.entry_id]


@pytest.fixture
async def notify(hass, hass_client_no_auth, setup_frame):
    """Post a notification as the frame would (needs the integration set up)."""
    client = await hass_client_no_auth()

    async def post(state: str, device_id: str = DEVICE_ID, **extra) -> dict:
        response = await client.post(
            "/api/esp32_photoframe/notify",
            json={"device_id": device_id, "device_name": "Frame", "state": state, **extra},
        )
        assert response.status == 200, await response.text()
        reply = await response.json()
        await hass.async_block_till_done()
        return reply

    return post
