"""DataUpdateCoordinator for ESP32 PhotoFrame."""

from __future__ import annotations

import asyncio
import base64
import copy
import ipaddress
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ble_wake import valid_mac
from .const import (
    API_BATTERY,
    API_CONFIG,
    API_DISPLAY_IMAGE,
    API_OTA_CHANNEL,
    API_OTA_STATUS,
    API_PROCESSING_SETTINGS,
    API_SENSOR,
    API_SYSTEM_INFO,
    DOMAIN,
    OTA_CHANNELS,
    SCHEDULE_FIELDS,
)
from .utils import normalize_firmware_version

_LOGGER = logging.getLogger(__name__)


class FrameUnreachable(HomeAssistantError):
    """The frame did not answer: asleep, or off the network."""


class FirmwareTarget(NamedTuple):
    """The exact OTA offer the user accepted. Legacy frames have no channel."""

    channel: str
    version: str

    @classmethod
    def from_status(cls, ota: dict[str, Any]) -> FirmwareTarget | None:
        if "channel" not in ota:
            return None
        channel = ota["channel"]
        version = ota.get("latest_version")
        if (
            channel not in OTA_CHANNELS
            or not isinstance(version, str)
            or not re.fullmatch(r"[A-Za-z0-9.+_-]{1,31}", version)
        ):
            raise HomeAssistantError("Check for firmware updates before installing")
        return cls(channel, version)


# How often an unverified going-to-sleep notice may make HA check the frame
_ASLEEP_CHECK_INTERVAL = 10.0
# The frame turns Wi-Fi off only after HA answers its notice, so wait first
_ASLEEP_CHECK_DELAY = 5.0


# Frame config keys never written to the config entry (see _save_cached_config)
_UNCACHED_CONFIG_KEYS = frozenset(
    {"access_token", "http_header_value", "openai_api_key", "google_api_key"}
)


def _without_secrets(config: dict[str, Any]) -> dict[str, Any]:
    """The config without its secrets, the schedules' own included."""
    out = {k: v for k, v in config.items() if k not in _UNCACHED_CONFIG_KEYS}
    if isinstance(out.get("rotate_schedules"), list):
        out["rotate_schedules"] = [
            (
                {k: v for k, v in s.items() if k not in _UNCACHED_CONFIG_KEYS}
                if isinstance(s, dict)
                else s
            )
            for s in out["rotate_schedules"]
        ]
    return out


def _schedule_list(value: Any) -> list[dict[str, Any]] | None:
    """A rotate_schedules value, or None when it isn't one."""
    if isinstance(value, list) and value and all(isinstance(s, dict) for s in value):
        return value
    return None


def _merge_schedules(
    base: list[dict[str, Any]], changes: list[dict[str, Any]], whole: bool = False
) -> list[dict[str, Any]]:
    """Schedules with per-id changes applied, as the frame merges a write.

    whole: changes is a whole rotate_schedules write and so the new set;
    otherwise base is the set and changes only touch the ids they name.
    """
    if whole:
        by_id = {s.get("id"): s for s in base}
        return [{**by_id.get(c.get("id"), {}), **c} for c in changes]
    by_id = {c.get("id"): c for c in changes if isinstance(c, dict)}
    return [{**s, **by_id.get(s.get("id"), {})} for s in base]


def _older_keys(schedules: list[dict[str, Any]]) -> dict[str, Any]:
    """The device-wide keys as the frame reports them: the first schedule's."""
    first = schedules[0]
    return {
        "rotation_mode": first.get("source", "storage"),
        "image_url": first.get("url", ""),
        "rotate_cron": [rule for s in schedules for rule in s.get("cron") or []],
    }


def _apply_config(config: dict[str, Any], changes: dict[str, Any]) -> None:
    """Apply a written config to a copy of the frame's, as the frame does."""
    written = _schedule_list(changes.get("rotate_schedules"))
    current = _schedule_list(config.get("rotate_schedules"))
    if written is None or current is None:
        config.update(changes)
        return
    # Next to rotate_schedules the frame ignores the older keys
    config.update({k: v for k, v in changes.items() if k not in SCHEDULE_FIELDS})
    config["rotate_schedules"] = _merge_schedules(current, written, whole=True)
    config.update(_older_keys(config["rotate_schedules"]))


def cached_image_path(hass: HomeAssistant, entry_id: str) -> str:
    """Where the last displayed image is kept between HA sessions.

    The frame only serves its current image while awake, so without a copy
    an HA restart shows no picture until the next rotation. It is raw bytes
    in a file rather than base64 in a Store: an image is a few hundred KB
    and changes on every rotation, and a JSON blob that size rewritten
    hourly is unkind to the SD cards most installs run on.
    """
    return hass.config.path(STORAGE_DIR, f"{DOMAIN}.image.{entry_id}")


class _AuthedSession:
    """Wraps HA's shared aiohttp session, attaching Basic auth to frame calls.

    The frame ignores the username; the password is the whole credential.
    Wrapping the session rather than passing ``auth=`` at each call site means
    a request added later cannot silently go out unauthenticated -- there are
    already fifteen across the coordinator, buttons and services. The header
    is only attached to requests under the frame's own base URL: anything
    else (GitHub release notes, for one) goes out exactly as a plain session
    would send it, so the frame password cannot reach a third party. The
    shared session itself is never mutated: it belongs to Home Assistant and
    is used by every other integration.
    """

    def __init__(self, session, authorization: str, base_url: str):
        self._session = session
        self._authorization = authorization
        # The trailing slash keeps ``http://frame`` from matching
        # ``http://frame.example.net``.
        self._base_url = base_url.rstrip("/") + "/"

    def __getattr__(self, name):
        return getattr(self._session, name)

    def is_frame_url(self, url) -> bool:
        """Whether ``url`` addresses the frame this session authenticates to."""
        url = str(url)
        return url == self._base_url[:-1] or url.startswith(self._base_url)

    def _with_auth(self, method, url, *args, **kwargs):
        if self.is_frame_url(url):
            # A header rather than ``auth=``: aiohttp 3.14 deprecates both
            # the ``auth`` argument and BasicAuth, and drops them in 4.0.
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("Authorization", self._authorization)
            kwargs["headers"] = headers
        return method(url, *args, **kwargs)

    def get(self, url, *args, **kwargs):
        return self._with_auth(self._session.get, url, *args, **kwargs)

    def post(self, url, *args, **kwargs):
        return self._with_auth(self._session.post, url, *args, **kwargs)

    def put(self, url, *args, **kwargs):
        return self._with_auth(self._session.put, url, *args, **kwargs)

    def patch(self, url, *args, **kwargs):
        return self._with_auth(self._session.patch, url, *args, **kwargs)

    def delete(self, url, *args, **kwargs):
        return self._with_auth(self._session.delete, url, *args, **kwargs)

    def head(self, url, *args, **kwargs):
        return self._with_auth(self._session.head, url, *args, **kwargs)

    def request(self, method, url, *args, **kwargs):
        return self._with_auth(
            lambda u, *a, **kw: self._session.request(method, u, *a, **kw),
            url,
            *args,
            **kwargs,
        )


def frame_authorization(password: str) -> str:
    """Basic ``Authorization`` header value for the frame's HTTP API.

    The frame ignores the username; the password is the whole credential.
    UTF-8 per RFC 7617, which is also what a browser sends to the frame's own
    web UI, so a non-ASCII password matches either way.
    """
    token = base64.b64encode(f"photoframe:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _authed_session(session, password: str, base_url: str):
    """Return the session unchanged when no password is configured."""
    if not password:
        return session
    return _AuthedSession(session, frame_authorization(password), base_url)


def normalize_address(address: str | None) -> str | None:
    """An IP address in canonical form, or None if it isn't one.

    An IPv4 client of a dual-stack socket shows up as ::ffff:a.b.c.d, and a
    link-local IPv6 one may carry a %scope; both compare as the bare address.
    """
    if not address:
        return None
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def link_local_mac(address: str | None) -> str | None:
    """The MAC an IPv6 link-local address was built from (EUI-64), if any.

    The frame's own link-local address is derived from its MAC, the same
    12 hex digits it reports as device_id; returned in that form.
    """
    try:
        ip = ipaddress.ip_address((address or "").split("%", 1)[0])
    except ValueError:
        return None
    if ip.version != 6 or not ip.is_link_local:
        return None
    iid = ip.packed[8:]
    if iid[3:5] != b"\xff\xfe":
        return None
    return bytes([iid[0] ^ 0x02, *iid[1:3], *iid[5:8]]).hex()


def _entry_password(entry: ConfigEntry) -> str:
    """The frame password: the options flow value wins over the setup value."""
    return entry.options.get(CONF_PASSWORD, entry.data.get(CONF_PASSWORD, "")) or ""


class PhotoFrameCoordinator(DataUpdateCoordinator):
    """Class to manage fetching PhotoFrame data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.host = entry.data[CONF_HOST]
        # A frame may require a password on its own HTTP API
        # (esp32-photoframe #130). Options win so it can be changed without
        # re-adding the integration; empty means the frame is open, which is
        # the firmware default.
        self._password = _entry_password(entry)
        self.session = _authed_session(async_get_clientsession(hass), self._password, self.host)
        self.entry = entry
        self.hass = hass

        # Store last known battery data to preserve when device is asleep
        self._last_battery_data = {}

        # Store last known OTA data to preserve when device is asleep. Seeded
        # with the versions from the config entry so the update entity has
        # something to show right after an HA restart, before the
        # (deep-sleeping) device has checked in again. The OTA state itself is
        # not kept: a restart cannot resume an install.
        self._last_ota_data: dict[str, Any] = dict(entry.data.get("cached_ota", {}))

        self._ota_lock = asyncio.Lock()
        pending_channel = entry.data.get("pending_channel")
        self.pending_channel = pending_channel if pending_channel in OTA_CHANNELS else None

        # Store last known sensor data to preserve when device is asleep
        self._last_sensor_data = {}
        self._last_processing_settings = {}
        # Serializes read/modify/write of the full processing-settings object
        self._processing_settings_lock = asyncio.Lock()
        # Bumped on every successful write; a polling refresh discards its
        # fetched snapshot when a write landed while the fetch was in flight
        self._processing_settings_version = 0

        # Store cached image uploaded by device (for deep sleep support)
        self._cached_image: bytes | None = None
        self._image_last_updated: datetime | None = None
        self._image_cache_path = cached_image_path(hass, entry.entry_id)

        # Track if last image fetch was successful (to prevent timestamp updates on failures)
        self._image_fetch_successful: bool = False

        # Track device online/offline state (set by explicit notifications)
        self._device_online: bool = True

        # The frame's addresses, one per IP family: the IPv4 address it
        # reports in system-info and the address an image poll reached it at.
        # A notification is only believed from one of them (or from the
        # configured host when that is an IP): the endpoint has no auth, and
        # the device_id it names is the frame's MAC, which anyone on the
        # network can learn. Kept in the entry so a restart doesn't forget
        # them while the frame sleeps.
        stored = dict(entry.data.get("frame_addresses") or {})
        # ("4" and "6" are how a development build stored them)
        legacy = [stored.get("4"), stored.get("6")]
        self._reported_addresses: set[str] = {
            a for a in map(normalize_address, [*(stored.get("reported") or []), *legacy]) if a
        }
        self._polled_address: str | None = normalize_address(stored.get("polled"))

        # Track last update time for availability
        self._last_update_time: datetime | None = None
        self._availability_timeout = timedelta(minutes=2)  # Device offline after 2 min
        self._availability_check_interval = timedelta(minutes=1)  # Check periodically when offline
        self._availability_check_task: asyncio.Task | None = None
        # Whether "offline during setup" was logged (once per frame, not every poll)
        self._setup_offline_warned = False
        self._last_asleep_check = -_ASLEEP_CHECK_INTERVAL
        # Counts the times the frame was marked online, so a slow sleep check
        # can tell it came back meanwhile
        self._online_count = 0

        # Cache last known config data from device. Seeded from the config entry
        # so firmware-gated entities resolve immediately after an HA restart,
        # before the (deep-sleeping) device has checked in again.
        self._last_config_data: dict[str, Any] = dict(entry.data.get("cached_config", {}))

        # Pending config changes to push to device when it next wakes up
        pending = entry.data.get("pending_config_changes", {})
        self._pending_config_changes: dict[str, Any] = (
            copy.deepcopy(pending) if isinstance(pending, dict) else {}
        )

        # A firmware install asked for while the frame slept, handed to it in
        # the reply to its next online notification (see view.py)
        queued = entry.data.get("pending_firmware_install", False)
        self._firmware_install_queued = queued is True
        self.firmware_install_target: FirmwareTarget | None = None
        if isinstance(queued, dict):
            try:
                self.firmware_install_target = FirmwareTarget.from_status(
                    {"channel": queued.get("channel"), "latest_version": queued.get("version")}
                )
                self._firmware_install_queued = True
            except HomeAssistantError:
                _LOGGER.warning("Ignoring malformed queued firmware install")
        # Set when the queued install was just handed over, until the update
        # entity picks it up to follow the install
        self._firmware_install_handed_over: bool | FirmwareTarget = False

        # One config push at a time: a schedule write lists every schedule
        self._push_lock = asyncio.Lock()

        # Device message from the most recent semantic (HTTP 400) rejection,
        # consumed by async_set_config to surface the error to the user
        self._last_rejection: str | None = None

        # System info
        self.system_info: dict[str, Any] = {}

        # Centralized device info for all entities
        device_name = entry.data.get("device_name", "ESP32-S3-PhotoPainter")
        device_id = entry.data.get("device_id")
        self.device_info = {
            "identifiers": {(DOMAIN, device_id if device_id else entry.entry_id)},
            "name": device_name,
            "manufacturer": "Waveshare",
            "model": "ESP32-S3-PhotoPainter",
        }

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            # Poll every 10 minutes for battery and OTA updates
            # Device will be marked offline after 2 minutes of no response
            update_interval=timedelta(minutes=10),
        )

        # Start availability monitoring task (background so it doesn't block HA bootstrap)
        self._availability_check_task = hass.async_create_background_task(
            self._availability_check_loop(),
            name=f"esp32_photoframe_{self.host}_availability_check",
        )

    def async_apply_entry_password(self) -> None:
        """Pick up a password changed through the options flow.

        The session is swapped in place rather than reloading the entry: the
        entities also write entry.options (media entity, rotate sensor, HA image
        serving), and every one of those would otherwise reload the whole
        integration. Callers read ``coordinator.session`` per request, so the
        next request uses the new credential.
        """
        password = _entry_password(self.entry)
        if password == self._password:
            return
        self._password = password
        self.session = _authed_session(async_get_clientsession(self.hass), password, self.host)

    async def async_restore_cached_image(self) -> None:
        """Load the image a previous HA session saved, if there is one."""
        path = self._image_cache_path

        def _read() -> tuple[bytes, float] | None:
            try:
                mtime = os.stat(path).st_mtime
                with open(path, "rb") as fp:
                    return fp.read(), mtime
            except FileNotFoundError:
                return None

        try:
            result = await self.hass.async_add_executor_job(_read)
        except OSError as err:
            _LOGGER.warning("Could not read the saved image for %s: %s", self.host, err)
            return
        if not result or not result[0]:
            return

        self._cached_image, mtime = result
        # The file is written the moment a changed image is seen, so its
        # mtime is when the picture last changed.
        self._image_last_updated = datetime.fromtimestamp(mtime)
        _LOGGER.debug("Restored cached current image (%d bytes)", len(self._cached_image))

    def _write_cached_image(self, image: bytes) -> None:
        """Save the image for the next HA session (runs in the executor).

        Written to a temporary name and renamed into place, so a restart
        mid-write never leaves a truncated picture to restore.
        """
        tmp = f"{self._image_cache_path}.tmp"
        with open(tmp, "wb") as fp:
            fp.write(image)
        os.replace(tmp, self._image_cache_path)

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data via library."""
        # Called periodically and when device sends notification
        # Notifications provide immediate updates, polling provides regular battery/OTA checks
        try:
            # Fetch battery first. The device is only awake for a brief window
            # (~10s) after waking from deep sleep, so we grab the highest-value
            # reading before anything slower. _fetch_battery never raises (it
            # returns {} on failure), so unlike the config fetch below it can't
            # short-circuit the rest of the update. This is the key fix for
            # battery levels going stale: previously config was fetched first
            # and, when it raised, battery was never attempted at all.
            _LOGGER.debug("Fetching battery data from %s", self.host)
            battery_data = await self._fetch_battery()

            # If we got battery data, update our cache and timestamp
            if battery_data:
                _LOGGER.debug(
                    "Battery data fetched successfully: %s%%",
                    battery_data.get("battery_level"),
                )
                self._last_battery_data = battery_data
                self._last_update_time = datetime.now()
            # Otherwise, use the last known battery data
            else:
                _LOGGER.debug("Using cached battery data")
                battery_data = self._last_battery_data

            # Fetch sensor data next (also cheap and time-sensitive)
            _LOGGER.debug("Fetching sensor data from %s", self.host)
            sensor_data = await self._fetch_sensor()

            # If we got sensor data, update our cache
            if sensor_data:
                _LOGGER.debug(
                    "Sensor data fetched successfully: %.1f°C, %.1f%%",
                    sensor_data.get("temperature", 0),
                    sensor_data.get("humidity", 0),
                )
                self._last_sensor_data = sensor_data
            # Otherwise, use the last known sensor data
            else:
                _LOGGER.debug("Using cached sensor data")
                sensor_data = self._last_sensor_data

            # Try to fetch config data (may fail if device is asleep)
            _LOGGER.debug("Fetching config data from %s", self.host)
            config_data = await self._fetch_config()
            _LOGGER.debug("Config data fetched: %s", bool(config_data))
            if config_data:
                # It answered, so it's awake whatever the last notification
                # said (an online notification can get lost)
                self.mark_online()
                self._last_config_data = config_data
                # Persist so firmware-gated entities and editable values survive
                # an HA restart while the device is asleep (config isn't fetched
                # again until it next wakes).
                self._save_cached_config()
                # Device is online — push any pending config changes now
                if self._pending_config_changes:
                    _LOGGER.info(
                        "Device online with %d pending config change(s), pushing",
                        len(self._pending_config_changes),
                    )
                    self.hass.async_create_task(self.async_push_pending_config())

            # Try to fetch processing settings (scale mode etc.); best-effort.
            # The snapshot only replaces the cache when no select write landed
            # while the fetch was in flight -- otherwise the write's newer
            # value must win (the return below reads the cache, not this
            # snapshot, for the same reason).
            settings_version = self._processing_settings_version
            fetched_settings = await self._fetch_processing_settings()
            if fetched_settings and settings_version == self._processing_settings_version:
                self._last_processing_settings = fetched_settings

            # A successful poll also delivers a channel change if the online
            # notification was lost. Read the last snapshot again at return
            # in case the user switches channels while we fetch the image.
            async with self._ota_lock:
                if await self._read_ota_status() and self.pending_channel:
                    await self._write_channel(self.pending_channel, retry=True)

            # System info: once, and again whenever the frame answers a poll,
            # since its reported address can change with a new DHCP lease
            if not self.system_info or config_data:
                _LOGGER.debug("Fetching system info from %s", self.host)
                system_info = await self._fetch_system_info()
                if system_info:
                    self.system_info = system_info
                    self._remember_reported_addresses(system_info)
                    self._remember_bt_wake(system_info)
                    self._apply_board_identity(system_info)

            # Self-healing: keep the ConfigEntry's device_id in sync with the id
            # the device reports (fixes a missing/incorrect id from initial
            # setup). Sourced from system-info, the canonical identity endpoint.
            remote_device_id = (self.system_info or {}).get("device_id")
            if (
                remote_device_id
                and remote_device_id != self.entry.data.get("device_id")
                and self._can_take_device_id(remote_device_id)
            ):
                _LOGGER.info(
                    "Updating ConfigEntry device_id from '%s' to '%s'",
                    self.entry.data.get("device_id"),
                    remote_device_id,
                )
                if self.entry.data.get("device_id"):
                    self._cancel_pending_ota()
                new_data = {**self.entry.data}
                new_data["device_id"] = remote_device_id
                self.hass.config_entries.async_update_entry(self.entry, data=new_data)

            # Try to fetch current image (may fail if device is asleep)
            _LOGGER.debug("Fetching current image from %s", self.host)
            try:
                await self.fetch_current_image()
            except (aiohttp.ClientError, UpdateFailed):
                # Keep existing cached image if fetch fails
                _LOGGER.debug("Failed to fetch current image, keeping cached version")

            if self._setup_offline_warned and (battery_data or config_data):
                self._setup_offline_warned = False
                _LOGGER.info("Device %s is back online", self.host)
            return {
                "config": self._get_effective_config(),
                "battery": battery_data,
                "ota": self._last_ota_data,
                "sensor": sensor_data,
                "processing_settings": self._last_processing_settings,
            }
        except (TimeoutError, aiohttp.ClientError, OSError, UpdateFailed) as err:
            # Device is likely offline/asleep - use cached data instead of failing
            if self._last_battery_data or self._last_ota_data or self._last_sensor_data:
                _LOGGER.debug("Device offline/asleep, using cached values: %s", err)
                return {
                    "config": self._get_effective_config(),
                    "battery": self._last_battery_data,
                    "ota": self._last_ota_data,
                    "sensor": self._last_sensor_data,
                    "processing_settings": self._last_processing_settings,
                }
            # Device is offline during setup (e.g., HA restart while device asleep)
            # Return empty data to allow integration to load - it will update when device wakes
            log = _LOGGER.debug if self._setup_offline_warned else _LOGGER.warning
            self._setup_offline_warned = True
            log(
                "Device offline during setup (likely in deep sleep), integration will update when device wakes: %s",
                err,
            )
            return {
                "config": self._get_effective_config(),
                "battery": {},
                "ota": {},
                "sensor": {},
                "processing_settings": self._last_processing_settings,
            }

    def _save_frame_addresses(self) -> None:
        stored = {"reported": sorted(self._reported_addresses), "polled": self._polled_address}
        if self.entry.data.get("frame_addresses") == stored:
            return
        _LOGGER.debug("Frame %s is at %s", self.host, stored)
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "frame_addresses": stored}
        )

    def _remember_reported_addresses(self, system_info: dict[str, Any]) -> None:
        """Take the addresses the frame reports (system-info "ip" and "ip6").

        Replaced as a whole on every report, so an address the frame no
        longer has stops being believed. Firmware that reports none leaves
        the set as it was.
        """
        ip6 = system_info.get("ip6")
        candidates = [system_info.get("ip"), *(ip6 if isinstance(ip6, list) else [])]
        reported = {a for a in map(normalize_address, candidates) if a}
        if reported:
            self._reported_addresses = reported
            # An address polled earlier that the frame no longer has (a new
            # DHCP lease) stops being believed with the rest
            if self._polled_address not in reported:
                self._polled_address = None
            self._save_frame_addresses()

    @property
    def bt_wake(self) -> dict[str, Any] | None:
        """How to wake the frame over Bluetooth (mac, mode), known while it sleeps too."""
        return self.entry.data.get("bt_wake")

    def _remember_bt_wake(self, system_info: dict[str, Any]) -> None:
        """Keep what system-info says about waking the frame ("bt_wake")."""
        known = self.bt_wake
        reported = system_info.get("bt_wake")
        wake = None
        # An empty address means the owner gave none, a missing one that the
        # frame couldn't read it
        if (
            isinstance(reported, dict)
            and reported.get("mac") != ""
            and (mac := valid_mac(reported.get("mac")) or (known or {}).get("mac"))
        ):
            wake = {"mac": mac, "mode": reported.get("mode", "pulse")}
        if wake != known:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, "bt_wake": wake}
            )

    def _remember_frame_address(self, address: str | None) -> None:
        """Take the address a poll reached the frame at."""
        address = normalize_address(address)
        if address and address != self._polled_address:
            self._polled_address = address
            self._save_frame_addresses()

    def _record_frame_address(self, response: aiohttp.ClientResponse) -> None:
        """Remember the address a response came from, if aiohttp still knows it.

        Only a response whose body hasn't arrived yet still holds its
        connection: aiohttp releases a small one as soon as it is buffered,
        before the caller sees it. The image response is large enough.
        """
        connection = getattr(response, "connection", None)
        transport = connection.transport if connection else None
        peer = transport.get_extra_info("peername") if transport else None
        self._remember_frame_address(peer[0] if peer else None)

    @property
    def frame_address(self) -> str | None:
        """An address of the frame's, if one is known."""
        return self._polled_address or next(iter(sorted(self._reported_addresses)), None)

    def is_frame_address(self, address: str | None) -> bool:
        """Whether a request from ``address`` can be the frame's own.

        True for the address the frame last answered a poll from, for the
        configured host when that is an IP, and for the IPv6 link-local
        address built from the frame's MAC (it may reach Home Assistant over
        IPv6 while being polled over IPv4). A frame that moved to a new
        address is believed again once a poll has reached it there.
        """
        address = normalize_address(address)
        if not address:
            return False
        if address == self._polled_address or address in self._reported_addresses:
            return True
        if address == normalize_address(urlsplit(self.host).hostname):
            return True
        device_id = (self.entry.data.get("device_id") or "").replace(":", "").lower()
        return bool(device_id) and link_local_mac(address) == device_id

    async def _fetch_config(self) -> dict[str, Any]:
        """Fetch config from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_CONFIG}",
                # Keep inside the device's ~10s post-wake window so a slow config
                # fetch can't block the update; battery/sensor are fetched first.
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    raise UpdateFailed(f"HTTP {response.status}")
                self._record_frame_address(response)
                return await response.json()
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            raise UpdateFailed(f"Failed to fetch config: {err}")

    async def _fetch_battery(self) -> dict[str, Any]:
        """Fetch battery data from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_BATTERY}",
                # Short timeout: battery is fetched first inside the ~10s wake
                # window and the endpoint responds quickly when the device is up.
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    _LOGGER.debug("Battery endpoint returned HTTP %s", response.status)
                    return {}
                self._record_frame_address(response)
                return await response.json()
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to fetch battery data: %s", err)
            return {}

    async def _fetch_processing_settings(self) -> dict[str, Any]:
        """Fetch processing settings (scale mode etc.) from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_PROCESSING_SETTINGS}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    _LOGGER.debug("Processing settings endpoint returned HTTP %s", response.status)
                    return {}
                return await response.json()
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            _LOGGER.debug("Failed to fetch processing settings: %s", err)
            return {}

    async def async_set_processing_settings(self, changes: dict[str, Any]) -> bool:
        """Merge changes into the device's processing settings and save them.

        The device's POST handler starts from defaults and overlays the given
        fields, so the FULL settings object must be sent -- fetch the current
        values first and merge the change in.
        """
        # The whole read/modify/write runs under a lock: concurrent changes
        # (e.g. parallel automation branches) would otherwise both merge into
        # the same snapshot and the last full-object POST would silently
        # revert the first change.
        async with self._processing_settings_lock:
            # A fresh snapshot is required: merging into a cached copy could
            # overwrite settings changed through the device web UI since the
            # cache was taken (the POST replaces the full object).
            current = await self._fetch_processing_settings()
            if not current:
                raise HomeAssistantError(
                    "PhotoFrame is unreachable; processing settings can only be "
                    "changed while the device is awake"
                )

            merged = {**current, **changes}
            try:
                async with self.session.post(
                    f"{self.host}{API_PROCESSING_SETTINGS}",
                    json=merged,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        raise HomeAssistantError(
                            f"PhotoFrame rejected the processing settings: HTTP {response.status}"
                        )
            except (TimeoutError, aiohttp.ClientError, OSError) as err:
                raise HomeAssistantError(f"Failed to update processing settings: {err}") from err

            self._last_processing_settings = merged
            self._processing_settings_version += 1
            if self.data is not None:
                self.async_set_updated_data({**self.data, "processing_settings": merged})
            return True

    async def _fetch_ota_status(self, *, for_write: bool) -> dict[str, Any]:
        """Fetch OTA status data from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_OTA_STATUS}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    _LOGGER.debug("OTA status endpoint returned HTTP %s", response.status)
                    return {}
                data = await response.json()
                if not isinstance(data, dict) or not data:
                    return {}
                # An unrecognized channel must not turn into a legacy install.
                if "channel" in data and data["channel"] not in OTA_CHANNELS:
                    return {}
                expected = self.entry.data.get("device_id")
                reported = data.get("device_id")
                # Early channel builds report identity only in system-info.
                if (
                    expected
                    and "channel" in data
                    and (for_write or self.pending_channel)
                    and not reported
                ):
                    info = await self._fetch_system_info(for_write=for_write)
                    if not isinstance(info, dict) or not info.get("device_id"):
                        return {}
                    reported = info["device_id"]
                if expected and reported and reported != expected:
                    _LOGGER.warning("Ignoring OTA status from a different frame")
                    self._cancel_pending_ota()
                    return {}
                current_version = str(data.get("current_version", "")).strip()
                latest_version = data.get("latest_version", "")
                if not isinstance(latest_version, str):
                    return {}
                latest_version = latest_version.strip()
                state = data.get("state", "idle")
                if (
                    state == "update_available"
                    and current_version
                    and latest_version
                    and normalize_firmware_version(current_version)
                    == normalize_firmware_version(latest_version)
                ):
                    _LOGGER.debug(
                        "Ignoring stale OTA update_available state for version %s",
                        current_version,
                    )
                    state = "idle"

                # Extract the fields we need from the OTA status response
                return {
                    **({"channel": data["channel"]} if data.get("channel") in OTA_CHANNELS else {}),
                    "current_version": current_version,
                    "latest_version": latest_version,
                    "state": state,
                    "progress_percent": data.get("progress_percent", 0),
                    "error_message": data.get("error_message", ""),
                }
        # A connect to a sleeping frame can hang until the timeout, which is no
        # ClientError (#17)
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as err:
            if for_write and isinstance(
                err, (TimeoutError, aiohttp.ClientConnectionError, OSError)
            ):
                raise FrameUnreachable("The frame did not answer") from err
            _LOGGER.debug("Failed to fetch OTA status: %r", err)
            return {}

    async def _read_ota_status(self, *, for_write: bool = False) -> dict[str, Any]:
        """Called under the OTA lock so an old poll cannot undo a channel switch."""
        ota = await self._fetch_ota_status(for_write=for_write)
        if ota:
            self._last_ota_data = ota
            self._save_cached_ota()
            if "channel" not in ota or self.pending_channel == ota["channel"]:
                self._set_pending_channel(None)
            target = self.firmware_install_target
            if self.firmware_install_queued and (
                ota.get("channel") != (target.channel if target else None)
                or (target and ota["latest_version"] and ota["latest_version"] != target.version)
            ):
                self.take_firmware_install_request(handed_over=False)
        return ota

    async def async_refresh_ota_status(self, *, for_write: bool = False) -> dict[str, Any]:
        """Refresh OTA data without running a full coordinator update."""
        async with self._ota_lock:
            ota = await self._read_ota_status(for_write=for_write)
            if ota:
                self.async_set_updated_data({**(self.data or {}), "ota": ota})
            return ota

    def _cancel_pending_ota(self) -> None:
        """A replacement frame must not inherit queued writes."""
        self._set_pending_channel(None)
        self.take_firmware_install_request(handed_over=False)

    def _set_pending_channel(self, channel: str | None) -> None:
        if channel != self.pending_channel:
            self.pending_channel = channel
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, "pending_channel": channel}
            )

    async def async_set_channel(self, channel: str) -> None:
        """Select a release channel separately from the image configuration."""
        async with self._ota_lock:
            if channel not in OTA_CHANNELS or "channel" not in self._last_ota_data:
                raise HomeAssistantError("Unsupported firmware channel")
            unchanged = channel == (self.pending_channel or self._last_ota_data["channel"])
            if unchanged and self.reported_asleep:
                return
            # Supersede old work before a wake can take the previous install.
            if not unchanged:
                self._cancel_pending_ota()
            try:
                if self.reported_asleep:
                    self._set_pending_channel(channel)
                else:
                    # After an HA restart even an apparently awake frame can be
                    # asleep. Verify its live identity and support before writing.
                    ota = await self._read_ota_status(for_write=True)
                    if "channel" not in ota:
                        raise HomeAssistantError("Could not verify the frame's release channel")
                    if ota["channel"] != channel:
                        await self._write_channel(channel, retry=False)
            except FrameUnreachable:
                if not unchanged:
                    self._set_pending_channel(channel)
            finally:
                self.async_set_updated_data({**self.data, "ota": self._last_ota_data})

    async def _write_channel(self, channel: str, *, retry: bool) -> None:
        """Keep a sleeping frame's choice queued through connection failures and busy wakes."""
        try:
            async with self.session.put(
                f"{self.host}{API_OTA_CHANNEL}",
                json={"channel": channel},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 409:
                    if retry:
                        return
                    raise HomeAssistantError("Firmware check or installation in progress")
                if response.status != 200:
                    raise HomeAssistantError(f"Channel change failed: HTTP {response.status}")
                payload = await response.json(content_type=None)
                if not isinstance(payload, dict) or payload.get("status") != "success":
                    raise HomeAssistantError("Channel change rejected")
        except (aiohttp.ClientConnectionError, TimeoutError, OSError):
            self._set_pending_channel(channel)
            return
        except (HomeAssistantError, aiohttp.ClientError, ValueError) as err:
            if retry:
                _LOGGER.warning("Queued firmware channel change failed: %s", err)
                return
            raise HomeAssistantError(f"Could not set release channel: {err}") from err

        # The frame clears the old offer before switching to the new source.
        if self._last_ota_data.get("channel") != channel:
            self._last_ota_data = {
                "current_version": self._last_ota_data.get("current_version", ""),
                "channel": channel,
                "state": "idle",
                "latest_version": "",
            }
            self._save_cached_ota()
        self._set_pending_channel(None)

    async def async_post_ota(
        self, action: str, timeout: int, target: FirmwareTarget | None = None
    ) -> dict[str, Any]:
        """Call an OTA action and validate its JSON response."""
        try:
            async with self.session.post(
                f"{self.host}/api/ota/{action}",
                headers=(
                    {"X-OTA-Channel": target.channel, "X-OTA-Version": target.version}
                    if target
                    else None
                ),
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status != 200:
                    raise HomeAssistantError(f"OTA {action} failed: HTTP {response.status}")
                try:
                    payload = await response.json(content_type=None)
                except ValueError as err:
                    raise HomeAssistantError(
                        f"OTA {action} failed: unexpected reply from the frame"
                    ) from err
                if not isinstance(payload, dict):
                    raise HomeAssistantError(
                        f"OTA {action} failed: unexpected reply from the frame"
                    )
                if payload.get("status") != "success":
                    raise HomeAssistantError(
                        payload.get("message", f"Device rejected OTA {action}")
                    )
        except (aiohttp.ClientConnectionError, TimeoutError) as err:
            raise FrameUnreachable(f"OTA {action} failed: the frame did not answer") from err
        except aiohttp.ClientError as err:
            raise HomeAssistantError(f"OTA {action} failed: {err}") from err
        return payload

    async def _fetch_sensor(self) -> dict[str, Any]:
        """Fetch sensor data (temperature/humidity) from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_SENSOR}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    _LOGGER.debug("Sensor endpoint returned HTTP %s", response.status)
                    return {}
                data = await response.json()
                # Only return data if sensor is available and read was successful
                if data.get("status") == "ok":
                    return {
                        "temperature": data.get("temperature"),
                        "humidity": data.get("humidity"),
                        "available": True,
                    }
                else:
                    _LOGGER.debug("Sensor not available or read error: %s", data.get("status"))
                    return {"available": False}
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to fetch sensor data: %s", err)
            return {}

    async def _fetch_system_info(self, *, for_write: bool = False) -> dict[str, Any]:
        """Fetch system info from photoframe."""
        try:
            async with self.session.get(
                f"{self.host}{API_SYSTEM_INFO}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    _LOGGER.debug("System info endpoint returned HTTP %s", response.status)
                    return {}
                return await response.json()
        except aiohttp.ClientError as err:
            if for_write and isinstance(err, aiohttp.ClientConnectionError):
                raise FrameUnreachable("The frame did not answer") from err
            _LOGGER.debug("Failed to fetch system info: %s", err)
            return {}

    def _apply_board_identity(self, system_info: dict[str, Any]) -> None:
        """Surface the real board as the HA device manufacturer/model.

        device_info is created before system info is known, so it defaults to the
        Waveshare PhotoPainter. Once the device reports its board_name (e.g.
        seeedstudio_reterminal_e1003 for a grayscale GC16 panel), update the
        registry so make/model are correct rather than always "Waveshare".
        """
        board = system_info.get("board_name") or ""
        if not board:
            return
        if board.startswith("seeedstudio"):
            manufacturer = "Seeed Studio"
        elif board.startswith("waveshare"):
            manufacturer = "Waveshare"
        else:
            manufacturer = "ESP32 PhotoFrame"
        if (
            self.device_info.get("manufacturer") == manufacturer
            and self.device_info.get("model") == board
        ):
            return
        self.device_info["manufacturer"] = manufacturer
        self.device_info["model"] = board
        # This entry's own device: identifiers alone no longer pick one device
        # (another integration's entry may reuse them), and the lookup by
        # identifiers is deprecated
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            if device.identifiers & self.device_info["identifiers"]:
                registry.async_update_device(device.id, manufacturer=manufacturer, model=board)

    async def fetch_current_image(self) -> None:
        """Fetch and cache the current image from the device."""
        # Reset success flag before attempting fetch
        self._image_fetch_successful = False

        try:
            from .const import API_CURRENT_IMAGE

            async with self.session.get(
                f"{self.host}{API_CURRENT_IMAGE}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    self._record_frame_address(response)
                    image = await response.read()
                    if image != self._cached_image:
                        self._cached_image = image
                        self._image_last_updated = datetime.now()
                        self._image_fetch_successful = True
                        try:
                            await self.hass.async_add_executor_job(self._write_cached_image, image)
                        except OSError as err:
                            _LOGGER.warning(
                                "Could not save the current image for %s: %s", self.host, err
                            )
                        _LOGGER.debug(
                            "Fetched changed current image (%d bytes)",
                            len(image),
                        )
                    else:
                        _LOGGER.debug("Current image is unchanged")
                elif response.status == 404:
                    _LOGGER.debug("No image currently displayed on device")
                    # Don't clear cache - keep showing last known image
                else:
                    _LOGGER.debug("Failed to fetch current image: HTTP %s", response.status)
                    # Don't clear cache - keep showing last known image
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to fetch current image: %s", err)
            # Don't clear cache - preserve last known image for offline support

    def _get_effective_config(self) -> dict[str, Any]:
        """Return effective config: last known device config merged with pending changes."""
        effective = {**self._last_config_data, **self._pending_config_changes}
        # Pending schedule changes are per id, over the frame's schedules
        changes = self._pending_config_changes.get("rotate_schedules")
        current = _schedule_list(self._last_config_data.get("rotate_schedules"))
        if isinstance(changes, list) and current is not None:
            effective["rotate_schedules"] = _merge_schedules(current, changes)
            effective.update(_older_keys(effective["rotate_schedules"]))
        return effective

    def _save_pending_config(self) -> None:
        """Persist pending config changes to config entry data."""
        new_data = {
            **self.entry.data,
            # Deep: Home Assistant skips the save when the data compares equal
            "pending_config_changes": copy.deepcopy(self._pending_config_changes),
        }
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    def _can_take_device_id(self, device_id: str) -> bool:
        """Whether this entry may switch to the device_id its host reports.

        Notifications are routed by device_id, so an entry taking another
        frame's id (whatever answers at this host could report one) would
        receive that frame's notifications and queued install. A frame swapped
        at the same address still gets its own id.
        """
        if not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{12}", device_id):
            _LOGGER.warning(
                "Frame at %s reports an invalid device_id; keeping the old one", self.host
            )
            return False
        for other in self.hass.config_entries.async_entries(DOMAIN):
            if other.entry_id != self.entry.entry_id and other.data.get("device_id") == device_id:
                _LOGGER.warning(
                    "Frame at %s reports device_id %s, which %s already has; keeping the old one",
                    self.host,
                    device_id,
                    other.title,
                )
                return False
        return True

    def _save_cached_config(self) -> None:
        """Persist the last known device config to the config entry.

        Lets firmware-gated entities (and last-known editable values) resolve
        right after an HA restart instead of waiting for the deep-sleeping
        device to check in. No-op when nothing changed to avoid needless writes.
        """
        # Secrets the frame reports and the integration never uses stay out
        # of the config entry, and so out of .storage and every backup
        cached = _without_secrets(self._last_config_data)
        if self.entry.data.get("cached_config") == cached:
            return
        new_data = {**self.entry.data, "cached_config": cached}
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    def _save_cached_ota(self) -> None:
        """Persist the firmware versions to the config entry.

        Same idea as _save_cached_config: the update entity can then report
        the installed and latest versions right after an HA restart instead
        of being unavailable until the frame next wakes. Only the versions and channel are
        kept; a cached "downloading" state would be a lie after a restart.
        """
        cached = {
            "current_version": self._last_ota_data.get("current_version", ""),
            "latest_version": self._last_ota_data.get("latest_version", ""),
        }
        if "channel" in self._last_ota_data:
            cached["channel"] = self._last_ota_data["channel"]
        if self.entry.data.get("cached_ota") == cached:
            return
        new_data = {**self.entry.data, "cached_ota": cached}
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    def is_key_pending(self, key: str) -> bool:
        """Return True if the given config key has an unpushed pending change."""
        if key in SCHEDULE_FIELDS:
            changes = self._pending_config_changes.get("rotate_schedules") or []
            if any(SCHEDULE_FIELDS[key] in c for c in changes if isinstance(c, dict)):
                return True
        return key in self._pending_config_changes

    @property
    def can_queue_firmware_install(self) -> bool:
        """Whether the frame's firmware installs an update HA queued for its next wake.

        Firmware that reports auto_update also reads install_update from the
        reply to its online notification; older firmware ignores it.
        """
        return "auto_update" in self._last_config_data

    async def async_check_asleep(self) -> None:
        """Take an unverified going-to-sleep notice if the frame no longer answers."""
        # At most one check per interval, however many notices arrive
        now = time.monotonic()
        if now - self._last_asleep_check < _ASLEEP_CHECK_INTERVAL:
            return
        self._last_asleep_check = now
        online_count = self._online_count
        await asyncio.sleep(_ASLEEP_CHECK_DELAY)
        try:
            async with self.session.get(
                f"{self.host}{API_BATTERY}", timeout=aiohttp.ClientTimeout(total=10)
            ):
                return  # any answer, even an error status, means it's awake
        except (TimeoutError, aiohttp.ClientError, OSError):
            pass
        if self._online_count == online_count:
            self._device_online = False
            self.async_set_updated_data(self.data)

    def mark_online(self) -> None:
        """Note that the frame is awake."""
        self._device_online = True
        self._online_count += 1

    @property
    def reported_asleep(self) -> bool:
        """Whether the frame said it was going to sleep and hasn't checked in since."""
        return not self._device_online

    @property
    def firmware_install_queued(self) -> bool:
        """Whether a firmware install waits for the frame's next wake."""
        return self._firmware_install_queued

    def queue_firmware_install(self, target: FirmwareTarget | None) -> None:
        """Keep the original target even if the frame falls asleep mid-request."""
        if self.pending_channel or (target.channel if target else None) != self.data.get(
            "ota", {}
        ).get("channel"):
            raise HomeAssistantError("The firmware channel changed; check for updates again")
        self.firmware_install_target = target
        self._set_firmware_install_queued(True)

    def firmware_install_reply(self, channel: Any) -> dict[str, Any]:
        """Hand a saved offer to a matching wake under the frame's channel guard."""
        if not self.firmware_install_queued or self.pending_channel:
            return {}
        target = self.firmware_install_target
        if target and channel is None:
            # First channel-aware builds have guarded HTTP installs only.
            return {}
        expected = target.channel if target else None
        if channel != expected or self.data.get("ota", {}).get("channel") != expected:
            self.take_firmware_install_request(handed_over=False)
            return {}
        self.take_firmware_install_request()
        if target:
            return {
                "install_update": True,
                "install_channel": target.channel,
                "install_version": target.version,
            }
        return {"install_update": True}

    def take_firmware_install_request(self, handed_over: bool = True) -> bool:
        """Return whether an install is queued, and clear it: the frame is being told.

        handed_over: the frame runs it on its own (the notify reply), so the
        update entity should follow it; False when the caller installs it.
        """
        if not self._firmware_install_queued:
            return False
        self._firmware_install_handed_over = (
            (self.firmware_install_target or True) if handed_over else False
        )
        self._set_firmware_install_queued(False)
        return True

    def pop_firmware_install_handover(self) -> bool | FirmwareTarget:
        """Return the handed-off target once, or True for a legacy install."""
        handed_over = self._firmware_install_handed_over
        self._firmware_install_handed_over = False
        return handed_over

    def _set_firmware_install_queued(self, queued: bool) -> None:
        self._firmware_install_queued = queued
        # Persisted, so a queued install survives an HA restart like pending
        # config changes do
        if not queued:
            self.firmware_install_target = None
        target = self.firmware_install_target
        new_data = {
            **self.entry.data,
            "pending_firmware_install": target._asdict() if target else queued,
        }
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        self.async_update_listeners()

    @property
    def has_config_data(self) -> bool:
        """Return True if we have any knowledge of the device's config.

        False means we've never successfully talked to the device in this
        HA session and have no pending edits either — in that case config
        controls should be disabled because we have no current value to show.
        """
        return bool(self._last_config_data or self._pending_config_changes)

    @staticmethod
    async def _response_message(response: aiohttp.ClientResponse) -> str:
        """Extract the device's error message from a config response, if any."""
        try:
            body = await response.json(content_type=None)
            if isinstance(body, dict) and isinstance(body.get("message"), str):
                return body["message"]
        except (aiohttp.ClientError, ValueError):
            pass
        return ""

    def _drop_schedule_change(self, schedule_id: Any, field: str, value: Any) -> None:
        """Clear one pending schedule field change, unless it changed since."""
        changes = []
        for change in self._pending_config_changes.get("rotate_schedules") or []:
            if not isinstance(change, dict):
                continue
            if change.get("id") == schedule_id and change.get(field) == value:
                change = {k: v for k, v in change.items() if k != field}
            if set(change) - {"id"}:
                changes.append(change)
        if changes:
            self._pending_config_changes["rotate_schedules"] = changes
        else:
            self._pending_config_changes.pop("rotate_schedules", None)

    def _clear_pushed(self, pushed: dict[str, Any]) -> None:
        """Clear the pushed changes, keeping any made while the push ran."""
        for key, value in pushed.items():
            if key == "rotate_schedules":
                for change in value:
                    for field, field_value in change.items():
                        if field != "id":
                            self._drop_schedule_change(change.get("id"), field, field_value)
            elif self._pending_config_changes.get(key) == value:
                self._pending_config_changes.pop(key)

    async def _push_schedule_changes_individually(self) -> None:
        """Retry each pending schedule field change as its own write.

        One bad change (e.g. a cron rule) then drops only itself.
        """
        changes = [
            (c.get("id"), field, value)
            for c in self._pending_config_changes.get("rotate_schedules") or []
            if isinstance(c, dict)
            for field, value in c.items()
            if field != "id"
        ]
        for schedule_id, field, value in changes:
            current = _schedule_list(self._last_config_data.get("rotate_schedules")) or []
            if schedule_id not in [s.get("id") for s in current]:
                self._drop_schedule_change(schedule_id, field, value)
                continue
            body = {
                "rotate_schedules": [
                    {
                        "id": s.get("id"),
                        "cron": list(s.get("cron") or []),
                        **({field: value} if s.get("id") == schedule_id else {}),
                    }
                    for s in current
                ]
            }
            async with self.session.patch(
                f"{self.host}{API_CONFIG}",
                json=body,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    _apply_config(self._last_config_data, body)
                    self._drop_schedule_change(schedule_id, field, value)
                elif response.status == 400:
                    msg = await self._response_message(response)
                    self._last_rejection = msg or f"invalid {field} for schedule {schedule_id}"
                    self._drop_schedule_change(schedule_id, field, value)
                    _LOGGER.error(
                        "Device rejected schedule %s %s (%s); discarding the change",
                        schedule_id,
                        field,
                        self._last_rejection,
                    )
                else:
                    _LOGGER.warning(
                        "Failed to push schedule %s %s: HTTP %s; will retry later",
                        schedule_id,
                        field,
                        response.status,
                    )

    async def _push_config_keys_individually(self, config: dict[str, Any]) -> None:
        """Retry a rejected batch one key at a time, discarding rejected keys.

        The device validates config semantically and rejects the whole PATCH
        on the first invalid value, so a single bad entry (e.g. a typoed cron
        rule) would otherwise wedge every other queued change in the pending
        queue forever. Keys the device accepts are applied and cleared; keys
        it rejects with HTTP 400 are dropped with an error so the queue heals.
        """
        for key, value in config.items():
            if key not in self._pending_config_changes:
                continue
            try:
                if key == "rotate_schedules":
                    await self._push_schedule_changes_individually()
                    continue
                async with self.session.patch(
                    f"{self.host}{API_CONFIG}",
                    json={key: value},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        _apply_config(self._last_config_data, {key: value})
                        self._pending_config_changes.pop(key, None)
                    elif response.status == 400:
                        msg = await self._response_message(response)
                        self._last_rejection = msg or f"invalid value for {key}"
                        self._pending_config_changes.pop(key, None)
                        _LOGGER.error(
                            "Device rejected config %r (%s); discarding the change",
                            key,
                            self._last_rejection,
                        )
                    else:
                        _LOGGER.warning(
                            "Failed to push config %r: HTTP %s; will retry later",
                            key,
                            response.status,
                        )
            except aiohttp.ClientError as err:
                _LOGGER.debug("Device went away during per-key config push: %s", err)
                break
        self._save_pending_config()
        self.async_update_listeners()
        # Re-fetch so any optimistic value from a rejected key is replaced by
        # the device's actual config.
        self.hass.async_create_task(self.async_request_refresh())

    async def async_push_pending_config(self) -> bool:
        """Push all pending config changes to device via PATCH /api/config."""
        async with self._push_lock:
            return await self._async_push_pending_config()

    async def _async_push_pending_config(self) -> bool:
        queued = self._pending_config_changes
        cached_schedules = _schedule_list(self._last_config_data.get("rotate_schedules"))
        if "rotate_schedules" in queued or (
            cached_schedules is not None and any(k in queued for k in SCHEDULE_FIELDS)
        ):
            # A schedule write lists every schedule: build it on the frame's
            # current ones, not on a cached copy
            try:
                if fresh := await self._fetch_config():
                    self._last_config_data = fresh
                    self._save_cached_config()
            except UpdateFailed as err:
                _LOGGER.debug("Frame config unreadable, schedule changes stay pending: %s", err)
                return False
        self._fold_schedule_changes()
        if not self._pending_config_changes:
            return True

        pending = copy.deepcopy(self._pending_config_changes)
        config_to_push = self._config_to_push()
        _LOGGER.info("Pushing %d pending config change(s) to device", len(config_to_push))
        try:
            async with self.session.patch(
                f"{self.host}{API_CONFIG}",
                json=config_to_push,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 400:
                    # Semantic rejection, not an offline device: some value in
                    # the batch is invalid. Retry per key so the valid changes
                    # still apply and only the bad one is dropped.
                    msg = await self._response_message(response)
                    _LOGGER.warning(
                        "Device rejected pending config (%s); retrying keys individually",
                        msg or "no message",
                    )
                    await self._push_config_keys_individually(config_to_push)
                    return False
                if response.status != 200:
                    _LOGGER.warning("Failed to push pending config: HTTP %s", response.status)
                    return False
                # Merge pushed values into last-known config so effective config stays correct
                _apply_config(self._last_config_data, config_to_push)
                self._clear_pushed(pending)
                self._save_pending_config()
                # Notify entities so they clear the pending indicator
                self.async_update_listeners()
                _LOGGER.info("Pending config changes pushed successfully")
                # Re-fetch full config from device: the user may have edited
                # settings from the device web UI while HA was offline, so we
                # want those to show up in HA too.
                self.hass.async_create_task(self.async_request_refresh())
                return True
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to push pending config to device: %s", err)
            return False

    @property
    def schedules(self) -> list[dict[str, Any]] | None:
        """The frame's rotate_schedules, or None on firmware without them."""
        return _schedule_list(self._get_effective_config().get("rotate_schedules"))

    def _schedule_change(
        self, config: dict[str, Any], schedule_ids: list[str] | None
    ) -> dict[str, Any]:
        """A change with its older device-wide keys moved onto schedules.

        Alone they would set every schedule: on a frame with rotate_schedules
        they change the given schedules (the first by default) instead, kept
        as per-id changes on top of those already pending.
        """
        schedules = self.schedules
        fields = {k: v for k, v in config.items() if k in SCHEDULE_FIELDS}
        if schedules is None or not fields:
            return config
        known = [s.get("id") for s in schedules]
        ids = [i for i in schedule_ids or known[:1] if i in known]
        pending = {
            c.get("id"): dict(c)
            for c in self._pending_config_changes.get("rotate_schedules") or []
            if isinstance(c, dict)
        }
        for schedule_id in ids:
            change = pending.setdefault(schedule_id, {"id": schedule_id})
            for key, value in fields.items():
                if key == "rotation_mode" and value == "sdcard":
                    value = "storage"
                change[SCHEDULE_FIELDS[key]] = list(value) if key == "rotate_cron" else value
        out = {k: v for k, v in config.items() if k not in fields}
        if pending:
            out["rotate_schedules"] = list(pending.values())
        return out

    def _fold_schedule_changes(self) -> None:
        """Fit pending changes to the schedules the frame now reports.

        Older keys queued before the frame had schedules go to the first one;
        schedule changes for a frame that no longer has schedules are dropped.
        """
        pending = self._pending_config_changes
        has_schedules = _schedule_list(self._last_config_data.get("rotate_schedules")) is not None
        if not has_schedules and "rotate_schedules" in pending:
            _LOGGER.warning("Frame no longer has rotate_schedules; dropping its schedule changes")
            pending.pop("rotate_schedules")
        elif has_schedules and any(k in pending for k in SCHEDULE_FIELDS):
            older = {k: pending.pop(k) for k in list(pending) if k in SCHEDULE_FIELDS}
            pending.update(self._schedule_change(older, None))
        else:
            return
        self._save_pending_config()

    def _config_to_push(self) -> dict[str, Any]:
        """The pending changes as a PATCH body.

        rotate_schedules lists every schedule the frame has now, each with its
        id, cron and pending changes; the frame keeps the fields left out, so
        no token is sent.
        """
        config = dict(self._pending_config_changes)
        changes = config.get("rotate_schedules")
        current = _schedule_list(self._last_config_data.get("rotate_schedules"))
        if isinstance(changes, list) and current is not None:
            base = [{"id": s.get("id"), "cron": list(s.get("cron") or [])} for s in current]
            config["rotate_schedules"] = _merge_schedules(base, changes)
        return config

    async def async_set_config(
        self, config: dict[str, Any], schedule_ids: list[str] | None = None
    ) -> bool:
        """Cache a config change and push to device if it is currently available.

        Changes are always persisted so they are delivered on the next device
        wake-up even if the device is currently in deep sleep. On a frame with
        rotate_schedules, rotation_mode, image_url and rotate_cron change the
        schedules named by schedule_ids, the first by default.
        """
        # Older keys queued before, onto their schedule first, so this edit wins
        self._fold_schedule_changes()
        config = self._schedule_change(config, schedule_ids)
        # Optimistic update: reflect the change immediately in both caches
        # (schedule changes show through the effective config)
        self._pending_config_changes.update(config)
        self._last_config_data.update({k: v for k, v in config.items() if k != "rotate_schedules"})

        # Persist pending changes so they survive HA restarts
        self._save_pending_config()

        # Update coordinator data so all entities see the new values right away
        if self.data is not None:
            self.async_set_updated_data({**self.data, "config": self._get_effective_config()})

        # Attempt an immediate push if device is currently reachable
        if self.available:
            self._last_rejection = None
            await self.async_push_pending_config()
            if self._last_rejection:
                msg = self._last_rejection
                self._last_rejection = None
                raise HomeAssistantError(f"PhotoFrame rejected the change: {msg}")

        return True

    async def async_display_image(self, image_data: bytes) -> bool:
        """Send image to photoframe for display."""
        try:
            async with self.session.post(
                f"{self.host}{API_DISPLAY_IMAGE}",
                data=image_data,
                headers={"Content-Type": "image/jpeg"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    _LOGGER.error("Failed to display image: HTTP %s", response.status)
                    return False
                return True
        except aiohttp.ClientError as err:
            _LOGGER.error("Failed to display image: %s", err)
            return False

    @property
    def available(self) -> bool:
        """Return if device is available based on explicit online/offline state and timeout.

        Device is considered available if:
        1. Explicitly marked as online (_device_online = True), AND
        2. Either has recent successful update OR within timeout period
        """
        # If device explicitly notified offline, it's unavailable
        if not self._device_online:
            return False

        # If no update time recorded yet, unavailable
        if self._last_update_time is None:
            return False

        # Check if within timeout period
        time_since_update = datetime.now() - self._last_update_time
        return time_since_update < self._availability_timeout

    async def _availability_check_loop(self) -> None:
        """Periodically check device availability when offline."""
        while True:
            try:
                # Wait for the check interval
                await asyncio.sleep(self._availability_check_interval.total_seconds())

                # Only check if device is currently unavailable; a frame that
                # said it's going to sleep says when it's back
                if not self.available and not self.reported_asleep:
                    _LOGGER.debug("Device unavailable, checking if it's back online")
                    try:
                        # Try to refresh data to check if device is back
                        await self.async_request_refresh()
                        if self.available:
                            _LOGGER.info("Device is back online")
                    except Exception:
                        _LOGGER.debug("Availability check failed", exc_info=True)
            except asyncio.CancelledError:
                _LOGGER.debug("Availability check task cancelled")
                break
            except Exception:
                _LOGGER.exception("Error in availability check loop")
                # Wait before retrying to avoid tight loop on persistent errors
                await asyncio.sleep(60)

    @property
    def has_storage(self) -> bool:
        """Return if device has storage (SD card or internal flash)."""
        return self.system_info.get("sdcard_inserted", True) or self.system_info.get(
            "has_flash_storage", False
        )  # Default sdcard_inserted to True for backward compatibility


class ProcessingSettingEntityMixin:
    """Availability and accessors for entities backed by one field of the
    device's processing settings (written via async_set_processing_settings).

    Firmware that predates the field never reports it, and the settings
    endpoint needs the device awake -- both make the entity unavailable.
    """

    _setting_key: str

    @property
    def _processing_settings(self) -> dict[str, Any]:
        return self.coordinator.data.get("processing_settings", {})

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.available
            and self._setting_key in self._processing_settings
        )


class PendingConfigEntityMixin:
    """Mixin for entities backed by a config key that may have pending changes.

    Subclasses set `_config_key` (the key in the device config dict they manage)
    and `_default_icon` (the normal icon). When that key has an unpushed pending
    change, the entity's icon switches to a progress-clock icon and
    `extra_state_attributes` exposes `pending_change: True`, giving users visual
    feedback that the setting will be applied on next device wake-up.
    """

    _config_key: str | None = None
    _default_icon: str | None = None

    @property
    def available(self) -> bool:
        """Editable whenever we have any known config state.

        Bypasses `CoordinatorEntity.available`'s `last_update_success` check
        so a transient polling failure (e.g. device dozing off after an
        auto-rotate cycle) doesn't lock the user out. But if we have never
        successfully fetched config and have no pending edits either — for
        example after an HA restart while the device is offline — we keep
        the control disabled because there is no current value to edit.
        """
        coordinator: PhotoFrameCoordinator | None = getattr(self, "coordinator", None)
        return coordinator is not None and coordinator.has_config_data

    @property
    def icon(self) -> str | None:
        coordinator: PhotoFrameCoordinator | None = getattr(self, "coordinator", None)
        if (
            coordinator is not None
            and self._config_key
            and coordinator.is_key_pending(self._config_key)
        ):
            return "mdi:progress-clock"
        return self._default_icon

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        coordinator: PhotoFrameCoordinator | None = getattr(self, "coordinator", None)
        if (
            coordinator is not None
            and self._config_key
            and coordinator.is_key_pending(self._config_key)
        ):
            return {"pending_change": True}
        return None
