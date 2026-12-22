"""Select platform for ESP32 PhotoFrame."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, OTA_CHANNELS
from .coordinator import (
    PendingConfigEntityMixin,
    PhotoFrameCoordinator,
    ProcessingSettingEntityMixin,
)
from .dynamic_entities import async_setup_firmware_gated_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the select platform."""
    coordinator: PhotoFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [
        PhotoFrameRotationModeSelect(coordinator, entry),
        PhotoFrameMediaEntitySelect(coordinator, entry, hass),
        PhotoFrameDisplayOrientationSelect(coordinator, entry),
        PhotoFrameScaleModeSelect(coordinator, entry),
        PhotoFrameFitBackgroundSelect(coordinator, entry),
        PhotoFrameDitherAlgorithmSelect(coordinator, entry),
        PhotoFrameToneModeSelect(coordinator, entry),
        PhotoFrameColorMethodSelect(coordinator, entry),
        PhotoFrameRotateEnabledSensorSelect(coordinator, entry, hass),
    ]

    async_add_entities(entities)

    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "select",
        "channel",
        [lambda: PhotoFrameReleaseChannelSelect(coordinator, entry)],
        section="ota",
    )

    # Advanced network settings (#43): only firmware reporting ip_mode
    # supports static IP configuration.
    async_setup_firmware_gated_entities(
        hass,
        coordinator,
        async_add_entities,
        "select",
        "ip_mode",
        [lambda: PhotoFrameIpModeSelect(coordinator, entry)],
    )


class PhotoFrameReleaseChannelSelect(CoordinatorEntity, SelectEntity):
    """The frame's release channel, editable while it sleeps."""

    _attr_has_entity_name = True
    _attr_name = "Release channel"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:source-branch"
    _attr_options = list(OTA_CHANNELS)

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_release_channel"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        return self.coordinator.pending_channel or self.coordinator.data["ota"].get("channel")

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "pending": self.coordinator.pending_channel is not None,
            "reported_channel": self.coordinator.data["ota"].get("channel"),
        }

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_channel(option)


class PhotoFrameRotationModeSelect(PendingConfigEntityMixin, CoordinatorEntity, SelectEntity):
    """Rotation mode select for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_available = True  # Always editable, even when device is offline
    _config_key = "rotation_mode"
    _default_icon = "mdi:image-multiple"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_rotation_mode"
        self._attr_name = "Rotation mode"
        self._attr_device_info = coordinator.device_info

    @property
    def options(self) -> list[str]:
        """Return available rotation modes."""
        if not self.coordinator.has_storage:
            return ["url"]
        return ["storage", "url"]

    @property
    def current_option(self) -> str | None:
        """Return the current rotation mode."""
        config = self.coordinator.data.get("config", {})
        mode = config.get("rotation_mode", "storage")
        # Backwards compatibility: old firmware returns "sdcard"
        if mode == "sdcard":
            mode = "storage"
        return mode

    async def async_select_option(self, option: str) -> None:
        """Set the rotation mode."""
        await self.coordinator.async_set_config({"rotation_mode": option})


class PhotoFrameMediaEntitySelect(CoordinatorEntity, SelectEntity):
    """Media entity select for PhotoFrame image serving."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:camera"
    _attr_available = True  # Always editable, even when device is offline

    def __init__(
        self,
        coordinator: PhotoFrameCoordinator,
        entry: ConfigEntry,
        hass: HomeAssistant,
    ) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_media_entity"
        self._attr_name = "Media source"
        self._attr_device_info = coordinator.device_info
        self._hass = hass
        self._entry = entry

    @property
    def options(self) -> list[str]:
        """Return available camera and image entities."""
        from homeassistant.helpers import entity_registry as er

        entity_reg = er.async_get(self._hass)
        camera_entities = [
            entity.entity_id
            for entity in entity_reg.entities.values()
            if entity.domain in ("camera", "image")
        ]

        # Add state-based entities as well
        for state in self._hass.states.async_all():
            if state.domain in ("camera", "image") and state.entity_id not in camera_entities:
                camera_entities.append(state.entity_id)

        camera_entities.sort()
        return ["None"] + camera_entities

    @property
    def current_option(self) -> str | None:
        """Return the currently selected media entity."""
        return self._entry.options.get("media_entity_id") or "None"

    async def async_select_option(self, option: str) -> None:
        """Set the media entity."""
        # Update the config entry options
        new_options = dict(self._entry.options)
        new_options["media_entity_id"] = option if option != "None" else ""

        self._hass.config_entries.async_update_entry(self._entry, options=new_options)

        # Force state update
        self.async_write_ha_state()


class PhotoFrameDisplayOrientationSelect(PendingConfigEntityMixin, CoordinatorEntity, SelectEntity):
    """Display orientation select for PhotoFrame."""

    _attr_has_entity_name = True
    _attr_options = ["landscape", "portrait"]
    _attr_available = True  # Always editable, even when device is offline
    _config_key = "display_orientation"
    _default_icon = "mdi:phone-rotate-landscape"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_display_orientation"
        self._attr_name = "Display orientation"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the current display orientation."""
        config = self.coordinator.data.get("config", {})
        return config.get("display_orientation", "landscape")

    async def async_select_option(self, option: str) -> None:
        """Set the display orientation."""
        await self.coordinator.async_set_config({"display_orientation": option})


class PhotoFrameProcessingSelect(ProcessingSettingEntityMixin, CoordinatorEntity, SelectEntity):
    """Select backed by one field of the device's processing settings.

    These write via the processing-settings endpoint (synced to the server
    through the X-Processing-Settings header), not the config endpoint, so
    changes need the device awake; firmware that predates the field leaves
    the entity unavailable.
    """

    _attr_has_entity_name = True
    _unique_suffix: str
    _default: str

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{self._unique_suffix}"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the current value."""
        return self._processing_settings.get(self._setting_key, self._default)

    async def async_select_option(self, option: str) -> None:
        """Set the value."""
        await self.coordinator.async_set_processing_settings({self._setting_key: option})


class PhotoFrameScaleModeSelect(PhotoFrameProcessingSelect):
    """Photo scale mode (cover/fit) select for PhotoFrame."""

    _attr_options = ["cover", "fit"]
    _attr_icon = "mdi:crop"
    _attr_name = "Photo scale mode"
    _setting_key = "scaleMode"
    _unique_suffix = "scale_mode"
    _default = "cover"


class PhotoFrameFitBackgroundSelect(PhotoFrameProcessingSelect):
    """Letterbox background color select for PhotoFrame fit mode."""

    _attr_options = ["white", "black"]
    _attr_icon = "mdi:format-color-fill"
    _attr_entity_registry_enabled_default = False  # only relevant in fit mode
    _attr_name = "Fit background color"
    _setting_key = "backgroundColor"
    _unique_suffix = "fit_background_color"
    _default = "white"


class PhotoFrameDitherAlgorithmSelect(PhotoFrameProcessingSelect):
    """Dither algorithm select for PhotoFrame."""

    _attr_options = ["floyd-steinberg", "stucki", "burkes", "sierra"]
    _attr_icon = "mdi:blur-linear"
    _attr_entity_registry_enabled_default = False
    _attr_name = "Dither algorithm"
    _setting_key = "ditherAlgorithm"
    _unique_suffix = "dither_algorithm"
    _default = "floyd-steinberg"


class PhotoFrameToneModeSelect(PhotoFrameProcessingSelect):
    """Tone mapping mode select for PhotoFrame."""

    _attr_options = ["contrast", "scurve"]
    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_entity_registry_enabled_default = False
    _attr_name = "Tone mapping"
    _setting_key = "toneMode"
    _unique_suffix = "tone_mode"
    _default = "contrast"


class PhotoFrameColorMethodSelect(PhotoFrameProcessingSelect):
    """Color matching method select for PhotoFrame."""

    _attr_options = ["rgb", "lab"]
    _attr_icon = "mdi:palette"
    _attr_entity_registry_enabled_default = False
    _attr_name = "Color matching"
    _setting_key = "colorMethod"
    _unique_suffix = "color_method"
    _default = "rgb"


class PhotoFrameRotateEnabledSensorSelect(CoordinatorEntity, SelectEntity):
    """Binary sensor that gates auto-rotation on each wake.

    When the frame checks in on wake, HA reports the selected sensor's state;
    if it is off the device skips the rotation (and the e-paper refresh) and
    goes back to sleep until the next scheduled wake — e.g. only rotate when
    someone is home. Pick "None" to always rotate. For richer conditions,
    create a Template binary-sensor helper and select it here. This is HA-side
    logic, stored in the config entry options and never sent to the device.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:motion-sensor"
    _attr_available = True  # Always editable, even when device is offline

    def __init__(
        self,
        coordinator: PhotoFrameCoordinator,
        entry: ConfigEntry,
        hass: HomeAssistant,
    ) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_rotate_enabled_sensor"
        self._attr_name = "Auto rotate enabled sensor"
        self._attr_device_info = coordinator.device_info
        self._hass = hass
        self._entry = entry

    @property
    def options(self) -> list[str]:
        """Return available binary_sensor entities."""
        from homeassistant.helpers import entity_registry as er

        entity_reg = er.async_get(self._hass)
        sensors = {
            entity.entity_id
            for entity in entity_reg.entities.values()
            if entity.domain == "binary_sensor"
        }
        for state in self._hass.states.async_all("binary_sensor"):
            sensors.add(state.entity_id)
        return ["None"] + sorted(sensors)

    @property
    def current_option(self) -> str | None:
        """Return the currently selected gating sensor."""
        return self._entry.options.get("rotate_sensor") or "None"

    async def async_select_option(self, option: str) -> None:
        """Set the gating sensor."""
        new_options = dict(self._entry.options)
        new_options["rotate_sensor"] = option if option != "None" else ""
        self._hass.config_entries.async_update_entry(self._entry, options=new_options)
        self.async_write_ha_state()


class PhotoFrameIpModeSelect(PendingConfigEntityMixin, CoordinatorEntity, SelectEntity):
    """IP configuration mode select for PhotoFrame (#43)."""

    _attr_has_entity_name = True
    _attr_options = ["dhcp", "static"]
    _attr_available = True  # Always editable, even when device is offline
    _config_key = "ip_mode"
    _default_icon = "mdi:ip-network-outline"

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_ip_mode"
        self._attr_name = "IP configuration"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the current IP mode."""
        config = self.coordinator.data.get("config", {})
        return config.get("ip_mode", "dhcp")

    async def async_select_option(self, option: str) -> None:
        """Set the IP mode.

        The firmware requires valid static_ip/netmask/gateway before accepting
        static mode; it rejects the change otherwise, and the per-key retry in
        the coordinator surfaces that as a discarded pending change.
        """
        await self.coordinator.async_set_config({"ip_mode": option})
