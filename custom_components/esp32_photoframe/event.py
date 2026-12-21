"""Event platform for ESP32 PhotoFrame: the frame's KEY button."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, EVENT_LONG_PRESS, SIGNAL_KEY_EVENT
from .coordinator import PhotoFrameCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the event platform."""
    coordinator: PhotoFrameCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PhotoFrameKeyEvent(coordinator, entry)])


class PhotoFrameKeyEvent(EventEntity):
    """A long press of the frame's KEY button.

    Firmware that supports it tells Home Assistant through the notify
    endpoint; only a notice from the frame's own address counts. Automations
    trigger on this entity's state changing. Always available: the frame
    sleeps between presses, which says nothing about the button.
    """

    _attr_has_entity_name = True
    _attr_name = "KEY"
    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = [EVENT_LONG_PRESS]
    _attr_icon = "mdi:gesture-tap-hold"
    _attr_should_poll = False

    def __init__(self, coordinator: PhotoFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the event entity."""
        self._attr_unique_id = f"{entry.entry_id}_key"
        self._attr_device_info = coordinator.device_info
        self._entry_id = entry.entry_id

    async def async_added_to_hass(self) -> None:
        """Listen for the frame's key notices."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_KEY_EVENT.format(self._entry_id), self._async_pressed
            )
        )

    @callback
    def _async_pressed(self, event_type: str) -> None:
        self._trigger_event(event_type)
        self.async_write_ha_state()
