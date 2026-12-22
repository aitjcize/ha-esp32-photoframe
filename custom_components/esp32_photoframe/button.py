"""Button platform for ESP32 PhotoFrame."""

from __future__ import annotations

import asyncio
import logging

import aiohttp
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ble_wake import WAKE_MODES, async_ble_wake
from .const import DOMAIN
from .coordinator import PhotoFrameCoordinator
from .dynamic_entities import async_setup_firmware_gated_entities
from .timezones import async_resolve_timezone, remember_timezone_name

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the button platform."""
    coordinator: PhotoFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [
        PhotoFrameRotateButton(coordinator, entry),
        PhotoFrameRefreshButton(coordinator, entry),
        PhotoFrameSleepButton(coordinator, entry),
        PhotoFrameUseHaTimezoneButton(coordinator, entry),
    ]

    async_add_entities(entities)
    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "button",
        lambda _config: coordinator.bt_wake is not None,
        [lambda: PhotoFrameWakeButton(coordinator, entry)],
    )
    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "button",
        "channel",
        [lambda: PhotoFrameCheckFirmwareButton(coordinator, entry)],
        section="ota",
    )


class PhotoFrameCheckFirmwareButton(CoordinatorEntity, ButtonEntity):
    """Refresh the offer after changing channels without installing it."""

    _attr_has_entity_name = True
    _attr_name = "Check for firmware updates"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:update"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_check_firmware"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        return self.coordinator.available and not self.coordinator.pending_channel

    async def async_press(self) -> None:
        await self.coordinator.async_post_ota("check", timeout=40)
        ota = await self.coordinator.async_refresh_ota_status()
        if not ota:
            raise HomeAssistantError("The frame did not report the result of its firmware check")
        if ota.get("state") == "error":
            raise HomeAssistantError(ota.get("error_message") or "Firmware check failed")


class PhotoFrameWakeButton(CoordinatorEntity, ButtonEntity):
    """Wake the frame through its built-in or external Bluetooth module."""

    _attr_has_entity_name = True
    _attr_name = "Wake via Bluetooth"
    _attr_icon = "mdi:bluetooth-connect"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_bt_wake"
        self._attr_device_info = coordinator.device_info
        self._wake_lock = asyncio.Lock()

    @property
    def _target(self) -> tuple[str, str] | None:
        """Use what the frame last reported even when its Wi-Fi is off."""
        wake = self.coordinator.bt_wake
        if not wake or wake["mode"] not in WAKE_MODES:
            return None
        return wake["mac"], wake["mode"]

    @property
    def available(self) -> bool:
        """Wake does not need an HTTP connection to the frame."""
        return self._target is not None

    async def async_press(self) -> None:
        """Only an explicit button press opens a Bluetooth connection."""
        if self._wake_lock.locked():
            raise HomeAssistantError("Bluetooth wake is already in progress")
        async with self._wake_lock:
            if not (target := self._target):
                raise HomeAssistantError("Configure Bluetooth wake on the frame first")
            await async_ble_wake(self.hass, *target)


class PhotoFrameUseHaTimezoneButton(CoordinatorEntity, ButtonEntity):
    """Set the frame's time zone to Home Assistant's own (esp32-photoframe #128).

    Goes through the same pending-config path as the Time zone text entity,
    so it works while the device sleeps and the change lands on its next
    check-in.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:home-clock"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_use_ha_timezone"
        self._attr_name = "Use Home Assistant time zone"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        """Editable whenever the config entities are (see PendingConfigEntityMixin)."""
        return self.coordinator.has_config_data

    async def async_press(self) -> None:
        """Handle the button press."""
        zone = self.hass.config.time_zone
        try:
            name, rule = await async_resolve_timezone(self.hass, zone)
        except ValueError as err:
            raise HomeAssistantError(
                f"Cannot use Home Assistant's time zone '{zone}'; set the Time zone entity "
                f"by hand instead ({err})"
            ) from err
        # Name before rule, for the reason given in PhotoFrameTimezoneText.
        remember_timezone_name(self.hass, self._entry, name)
        await self.coordinator.async_set_config({"timezone": rule})


class PhotoFrameRotateButton(CoordinatorEntity, ButtonEntity):
    """Rotate button for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_rotate"
        self._attr_name = "Rotate image"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.available

    async def async_press(self) -> None:
        """Handle the button press."""
        # Fire and forget - don't wait for the HTTP request to complete
        # This prevents timeout errors when image rotation takes a long time
        asyncio.create_task(self._trigger_rotation())
        _LOGGER.info("Image rotation triggered (fire-and-forget)")

    async def _trigger_rotation(self) -> None:
        """Trigger rotation in the background."""
        try:
            url = f"{self.coordinator.host}/api/rotate"
            _LOGGER.debug("Sending POST request to %s", url)
            async with self.coordinator.session.post(
                url,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as response:
                response_text = await response.text()
                _LOGGER.debug(
                    "Rotation response: HTTP %s, body: %s",
                    response.status,
                    response_text,
                )
                if response.status == 200:
                    _LOGGER.info("Successfully completed image rotation")
                    await self.coordinator.async_request_refresh()
                else:
                    _LOGGER.error(
                        "Failed to trigger rotation: HTTP %s, response: %s",
                        response.status,
                        response_text,
                    )
        except aiohttp.ClientError as err:
            _LOGGER.error("Failed to trigger rotation (ClientError): %s", err)
        except Exception:
            _LOGGER.exception("Failed to trigger rotation (unexpected error)")


class PhotoFrameRefreshButton(CoordinatorEntity, ButtonEntity):
    """Refresh button to check device availability."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:refresh-circle"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_refresh"
        self._attr_name = "Refresh status"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        """Refresh button is always available."""
        return True

    async def async_press(self) -> None:
        """Handle the button press."""
        _LOGGER.info("Manual refresh requested - checking device availability")
        await self.coordinator.async_request_refresh()


class PhotoFrameSleepButton(CoordinatorEntity, ButtonEntity):
    """Deep sleep button for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:sleep"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_sleep"
        self._attr_name = "Enter deep sleep"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.available

    async def async_press(self) -> None:
        """Handle the button press."""
        # Fire and forget - device will go to sleep immediately
        asyncio.create_task(self._trigger_sleep())
        _LOGGER.info("Deep sleep triggered (fire-and-forget)")

    async def _trigger_sleep(self) -> None:
        """Trigger deep sleep in the background."""
        try:
            url = f"{self.coordinator.host}/api/sleep"
            _LOGGER.debug("Sending POST request to %s", url)
            async with self.coordinator.session.post(
                url,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                response_text = await response.text()
                _LOGGER.debug("Sleep response: HTTP %s, body: %s", response.status, response_text)
                if response.status == 200:
                    _LOGGER.info("Device entering deep sleep")
                else:
                    _LOGGER.error(
                        "Failed to trigger sleep: HTTP %s, response: %s",
                        response.status,
                        response_text,
                    )
        except aiohttp.ClientError as err:
            _LOGGER.error("Failed to trigger sleep (ClientError): %s", err)
        except Exception:
            _LOGGER.exception("Failed to trigger sleep (unexpected error)")
