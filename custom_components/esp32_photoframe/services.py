"""Services for ESP32 PhotoFrame integration."""

from __future__ import annotations

import asyncio
import logging

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from . import ble_wake
from .const import DOMAIN, SERVICE_DISPLAY_IMAGE, SERVICE_ROTATE, SERVICE_WAKE
from .coordinator import PhotoFrameCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_DISPLAY_IMAGE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
    }
)


def _wake_address(value: object) -> str:
    if (mac := ble_wake.valid_mac(value)) is None:
        raise vol.Invalid("not a Bluetooth address")
    return mac


SERVICE_WAKE_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): _wake_address,
        vol.Required("mode"): vol.In(ble_wake.WAKE_MODES),
    }
)

# Below the photo frame server's own limit, so that it gets the answer
WAKE_TIMEOUT = 25


def _first_frame(hass: HomeAssistant) -> PhotoFrameCoordinator:
    """The frame added first, of those loaded: the one the old services act on."""
    loaded = hass.data.get(DOMAIN, {})
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id in loaded:
            return loaded[entry.entry_id]
    raise HomeAssistantError("No photo frame is loaded")


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register services for the integration."""

    async def handle_rotate(call: ServiceCall) -> None:
        """Handle the rotate service call."""
        coordinator = _first_frame(hass)
        try:
            async with coordinator.session.post(
                f"{coordinator.host}/api/rotate",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    _LOGGER.info("Successfully triggered image rotation")
                    await coordinator.async_request_refresh()
                else:
                    _LOGGER.error("Failed to trigger rotation: HTTP %s", response.status)
        except aiohttp.ClientError as err:
            _LOGGER.error("Failed to trigger rotation: %s", err)

    async def handle_display_image(call: ServiceCall) -> None:
        """Handle the display_image service call."""
        coordinator = _first_frame(hass)
        entity_id = call.data["entity_id"]

        # Get the camera/image entity
        state = hass.states.get(entity_id)
        if state is None:
            _LOGGER.error("Entity %s not found", entity_id)
            return

        # For camera entities, get the image
        if state.domain == "camera":
            from homeassistant.components.camera import async_get_image

            try:
                image = await async_get_image(hass, entity_id)
                success = await coordinator.async_display_image(image.content)
                if success:
                    _LOGGER.info("Successfully displayed image from %s", entity_id)
                else:
                    _LOGGER.error("Failed to display image from %s", entity_id)
            except Exception:
                _LOGGER.exception("Error getting image from %s", entity_id)
        else:
            _LOGGER.error("Entity %s is not a camera", entity_id)

    async def handle_wake(call: ServiceCall) -> dict[str, str] | None:
        """Wake any frame by its module's address.

        The photo frame server asks for the response: "unreachable" and "busy"
        mean that nothing was sent, after "failed" the frame may have woken.
        """
        try:
            async with asyncio.timeout(WAKE_TIMEOUT):
                await ble_wake.async_ble_wake(hass, call.data["mac"], call.data["mode"])
        except (HomeAssistantError, TimeoutError) as err:
            message = str(err) or "Bluetooth wake timed out"
            if not call.return_response:
                raise HomeAssistantError(message) from err
            if isinstance(err, ble_wake.WakeOutOfReachError):
                status = "unreachable"
            elif isinstance(err, ble_wake.WakeBusyError):
                status = "busy"
            else:
                status = "failed"
            _LOGGER.warning("Could not wake a frame for the photo frame server: %s", message)
            return {"status": status, "error": message}
        return {"status": "sent"} if call.return_response else None

    hass.services.async_register(
        DOMAIN,
        SERVICE_WAKE,
        handle_wake,
        schema=SERVICE_WAKE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_ROTATE,
        handle_rotate,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_DISPLAY_IMAGE,
        handle_display_image,
        schema=SERVICE_DISPLAY_IMAGE_SCHEMA,
    )
