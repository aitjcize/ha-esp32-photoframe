"""The ESP32 PhotoFrame integration."""

from __future__ import annotations

import logging
import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import PhotoFrameCoordinator, cached_image_path
from .image_endpoint import async_ensure_image_token, async_track_image_url
from .services import async_register_services
from .timezones import async_setup_timezone_rules
from .view import async_setup_image_view

_LOGGER = logging.getLogger(__name__)

DATA_VIEWS_REGISTERED = f"{DOMAIN}_views_registered"

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.TEXT,
    Platform.BUTTON,
    Platform.IMAGE,
    Platform.TIME,
    Platform.UPDATE,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services: once, and also while every frame is asleep."""
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ESP32 PhotoFrame from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Register HTTP views before potentially failing operations so the
    # notify endpoint is available even when the device is temporarily
    # unreachable.  Views are registered once per HA session and persist
    # across integration reloads, so skip if already done.
    if not hass.data.get(DATA_VIEWS_REGISTERED):
        await async_setup_image_view(hass)
        hass.data[DATA_VIEWS_REGISTERED] = True

    # The secret in this frame's image URL (see image_endpoint.py)
    async_ensure_image_token(hass, entry)

    coordinator = PhotoFrameCoordinator(hass, entry)

    await coordinator.async_restore_cached_image()
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator

    # The frame password can change through the options flow.
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    # The time-zone entities resolve IANA names through the tz database; read
    # once per HA session, before the platforms that use it are set up.
    await async_setup_timezone_rules(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async_track_image_url(hass, entry, coordinator)

    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply a changed frame password to the running coordinator."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        coordinator.async_apply_entry_password()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)

        # Cancel availability check task
        if coordinator._availability_check_task:
            coordinator._availability_check_task.cancel()
            try:
                await coordinator._availability_check_task
            except Exception:
                _LOGGER.debug("Availability check ended with an error", exc_info=True)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the saved image when the frame is removed from Home Assistant."""
    path = cached_image_path(hass, entry.entry_id)
    try:
        await hass.async_add_executor_job(os.remove, path)
    except FileNotFoundError:
        pass
    except OSError as err:
        _LOGGER.warning("Could not delete %s: %s", path, err)
