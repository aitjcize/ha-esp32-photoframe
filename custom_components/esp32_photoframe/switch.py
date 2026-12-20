"""Switch platform for ESP32 PhotoFrame."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_PREVIOUS_IMAGE_URL, DOMAIN
from .coordinator import (
    PendingConfigEntityMixin,
    PhotoFrameCoordinator,
    ProcessingSettingEntityMixin,
)
from .dynamic_entities import async_setup_firmware_gated_entities
from .image_endpoint import ha_image_schedules, ha_image_url, is_ha_image_url

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the switch platform."""
    coordinator: PhotoFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities(
        [
            PhotoFrameAutoRotateSwitch(coordinator, entry),
            PhotoFrameCompressDynamicRangeSwitch(coordinator, entry),
            PhotoFrameDeepSleepSwitch(coordinator, entry),
            PhotoFrameUseHAImagesSwitch(coordinator, entry, hass),
        ]
    )

    # Legacy firmware only: the sleep schedule was superseded by the cron
    # rotation schedule, so this switch appears only while the device reports it.
    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "switch",
        "sleep_schedule_enabled",
        [lambda: PhotoFrameSleepScheduleSwitch(coordinator, entry)],
    )

    # Firmware that can install its own updates reports auto_update; older
    # firmware does not, and gets no switch it cannot act on.
    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "switch",
        "auto_update",
        [lambda: PhotoFrameAutoUpdateSwitch(coordinator, entry)],
    )


class PhotoFrameAutoRotateSwitch(PendingConfigEntityMixin, CoordinatorEntity, SwitchEntity):
    """Auto-rotate switch for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_available = True  # Always editable, even when device is offline
    _config_key = "auto_rotate"
    _default_icon = "mdi:rotate-3d-variant"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_auto_rotate"
        self._attr_name = "Auto rotate"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return true if auto-rotate is on."""
        config = self.coordinator.data.get("config", {})
        return config.get("auto_rotate", False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on auto-rotate."""
        await self.coordinator.async_set_config({"auto_rotate": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off auto-rotate."""
        await self.coordinator.async_set_config({"auto_rotate": False})


class PhotoFrameDeepSleepSwitch(PendingConfigEntityMixin, CoordinatorEntity, SwitchEntity):
    """Deep sleep switch for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_available = True  # Always editable, even when device is offline
    _config_key = "deep_sleep_enabled"
    _default_icon = "mdi:sleep"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_deep_sleep"
        self._attr_name = "Deep sleep"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return true if deep sleep is enabled."""
        config = self.coordinator.data.get("config", {})
        return config.get("deep_sleep_enabled", True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable deep sleep."""
        await self.coordinator.async_set_config({"deep_sleep_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable deep sleep."""
        await self.coordinator.async_set_config({"deep_sleep_enabled": False})


class PhotoFrameAutoUpdateSwitch(PendingConfigEntityMixin, CoordinatorEntity, SwitchEntity):
    """Let the frame install new firmware releases on its own.

    When on, the frame installs a published release that its once-a-day update
    check finds. Only registered while the frame's config reports auto_update.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _config_key = "auto_update"
    _default_icon = "mdi:update"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_auto_update"
        self._attr_name = "Auto update firmware"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return true if the frame installs firmware updates on its own."""
        config = self.coordinator.data.get("config", {})
        return bool(config.get("auto_update", False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on automatic firmware updates."""
        await self.coordinator.async_set_config({"auto_update": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off automatic firmware updates."""
        await self.coordinator.async_set_config({"auto_update": False})


class PhotoFrameUseHAImagesSwitch(CoordinatorEntity, SwitchEntity):
    """Use HA Images switch for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:home-assistant"
    _attr_available = True  # Always editable, even when device is offline

    def __init__(
        self,
        coordinator: PhotoFrameCoordinator,
        entry: ConfigEntry,
        hass: HomeAssistant,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_use_ha_images"
        self._attr_name = "Use HA images"
        self._attr_device_info = coordinator.device_info
        self._entry = entry
        self._hass = hass

    @property
    def is_on(self) -> bool:
        """Return true if HA image serving is enabled."""
        return self._entry.options.get("use_ha_images", False)

    def _frame_config(self, key: str) -> str:
        return ((self.coordinator.data or {}).get("config") or {}).get(key) or ""

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable HA image serving."""
        new_options = dict(self._entry.options)
        new_options["use_ha_images"] = True
        # Schedules already on HA images, else the first (the frame's only
        # URL on firmware without schedules)
        ids = ha_image_schedules(self.coordinator)
        # Remember the frame's own image URL so turning this off restores it;
        # schedules already on HA images keep the one saved then
        current = self._frame_config("image_url")
        if not ids and not is_ha_image_url(current):
            new_options[CONF_PREVIOUS_IMAGE_URL] = current
        self._hass.config_entries.async_update_entry(self._entry, options=new_options)
        self.async_write_ha_state()

        # Push image URL to device (cached if offline), at the address in the
        # frame's own Home Assistant URL setting: the one saved at setup may
        # be out of date
        image_url = ha_image_url(self._hass, self._entry, self._frame_config("ha_url"))
        await self.coordinator.async_set_config({"image_url": image_url}, *([ids] if ids else []))
        _LOGGER.info("Configured %s to use HA images", self._entry.title)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable HA image serving and give the frame its own image URL back."""
        new_options = dict(self._entry.options)
        new_options["use_ha_images"] = False
        previous = new_options.pop(CONF_PREVIOUS_IMAGE_URL, "")
        self._hass.config_entries.async_update_entry(self._entry, options=new_options)
        self.async_write_ha_state()

        # Home Assistant no longer serves this frame, so leaving its URL on the
        # image view would only fail every fetch
        ids = ha_image_schedules(self.coordinator)
        if ids:
            await self.coordinator.async_set_config({"image_url": previous}, ids)
        elif self.coordinator.schedules is None and is_ha_image_url(
            self._frame_config("image_url")
        ):
            await self.coordinator.async_set_config({"image_url": previous})
        _LOGGER.info("Disabled HA image serving for %s", self._entry.title)


class PhotoFrameSleepScheduleSwitch(PendingConfigEntityMixin, CoordinatorEntity, SwitchEntity):
    """Sleep schedule switch for PhotoFrame (legacy firmware only).

    The quiet-hours window was superseded by the cron rotation schedule, whose
    rules carry their own active hours. Newer firmware no longer reports
    sleep_schedule_enabled, so this entity is only registered while the device
    does (see async_setup_firmware_gated_entities).
    """

    _attr_has_entity_name = True
    _config_key = "sleep_schedule_enabled"
    _default_icon = "mdi:sleep"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_sleep_schedule"
        self._attr_name = "Sleep schedule"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return true if sleep schedule is enabled."""
        config = self.coordinator.data.get("config", {})
        return config.get("sleep_schedule_enabled", False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable sleep schedule."""
        await self.coordinator.async_set_config({"sleep_schedule_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable sleep schedule."""
        await self.coordinator.async_set_config({"sleep_schedule_enabled": False})


class PhotoFrameCompressDynamicRangeSwitch(
    ProcessingSettingEntityMixin, CoordinatorEntity, SwitchEntity
):
    """Compress-dynamic-range toggle for PhotoFrame image processing.

    Registry-disabled by default; written via the processing-settings
    endpoint, so it needs the device awake and firmware that reports the
    field.
    """

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:arrow-collapse-vertical"
    _setting_key = "compressDynamicRange"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_proc_compress_dynamic_range"
        self._attr_name = "Compress dynamic range"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return whether dynamic-range compression is enabled."""
        return bool(self._processing_settings.get(self._setting_key, True))

    async def async_turn_on(self, **kwargs) -> None:
        """Enable dynamic-range compression."""
        await self.coordinator.async_set_processing_settings({self._setting_key: True})

    async def async_turn_off(self, **kwargs) -> None:
        """Disable dynamic-range compression."""
        await self.coordinator.async_set_processing_settings({self._setting_key: False})
