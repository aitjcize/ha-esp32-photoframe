"""Image serving view for ESP32 PhotoFrame."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from ipaddress import ip_address

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import is_cloud_connection
from homeassistant.util import network as network_util

from .const import (
    CHIME_HEADER,
    CONF_CHIME_ENTITY,
    CONF_IMAGE_LOCAL_ONLY,
    CONF_IMAGE_TOKEN,
    DOMAIN,
    IMAGE_ENDPOINT_PATH,
)
from .coordinator import PhotoFrameCoordinator

_LOGGER = logging.getLogger(__name__)

# The image types the image view passes on. Anything else (HTML, SVG) would
# be served from Home Assistant's origin to whoever holds the token.
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/bmp", "image/gif", "image/webp"}

# Notifications from the wrong address are worth a warning, but anyone on the
# network can send them: at most one per frame in this many seconds
_WRONG_ADDRESS_LOG_INTERVAL = 600

_DEVICE_ID_RE = re.compile(r"[0-9a-fA-F]{12}")
_wrong_address_logged: dict[str, float] = {}


# Sent with every image response. no-cache still lets the frame revalidate
# with If-None-Match, which is what it does on each wake.
_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


def image_etag(body: bytes) -> str:
    """A strong ETag for an image: the start of its SHA-256."""
    return '"' + hashlib.sha256(body).hexdigest()[:16] + '"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Whether an If-None-Match header names this strong ETag.

    The header may list several. Weak (W/) and malformed entries never
    match: the frame only ever echoes the strong ETag it was given.
    """
    if not if_none_match:
        return False
    return any(candidate.strip() == etag for candidate in if_none_match.split(","))


def _image_response(
    body: bytes,
    content_type: str | None,
    if_none_match: str | None = None,
    chime: bool = False,
) -> web.Response:
    """An image response, typed only as an image and never sniffed.

    It carries an ETag; a request whose If-None-Match already names this
    image gets a 304 without it, and the frame skips the e-paper refresh
    (and its battery cost). With chime, a new image asks the frame to play
    its chime once the refresh is done; a 304 never does, since nothing new
    is shown, and the chime is not part of the ETag.
    """
    etag = image_etag(body)
    if etag_matches(if_none_match, etag):
        return web.Response(status=304, headers={**_NO_CACHE_HEADERS, "ETag": etag})
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if content_type not in _IMAGE_TYPES:
        content_type = "application/octet-stream"
    headers = {**_NO_CACHE_HEADERS, "ETag": etag, "X-Content-Type-Options": "nosniff"}
    if chime:
        headers[CHIME_HEADER] = "1"
    return web.Response(body=body, content_type=content_type, headers=headers)


def _clip(value: object, limit: int = 64) -> str:
    """A value from a request, safe to log: one line, bounded."""
    text = str(value).replace("\n", " ").replace("\r", " ")
    return text if len(text) <= limit else text[:limit] + "..."


def should_rotate(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether the frame should rotate on this wake.

    Gated by the configured binary_sensor ("Auto rotate enabled sensor"): the
    frame rotates only while that sensor is on. No sensor configured, or a
    sensor that is missing/unavailable/unknown, defaults to rotating so a
    misconfiguration never freezes the frame — the device itself fail-closes
    only when it can't reach HA at all. For richer conditions, users point
    this at a Template binary-sensor helper.
    """
    entity_id = (entry.options.get("rotate_sensor") or "").strip()
    if not entity_id:
        return True
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        _LOGGER.warning("Rotation-gate sensor %s unavailable; allowing rotation", entity_id)
        return True
    return state.state == "on"


def should_chime(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether the frame should chime after showing a new image.

    Follows the entity picked in "Chime sensor" (an input_boolean or a
    binary_sensor). Unlike the rotation gate this fails quiet: no entity, or
    one that is missing, unavailable or unknown, means no chime, so a broken
    setup never makes the frame sound at night.
    """
    entity_id = (entry.options.get(CONF_CHIME_ENTITY) or "").strip()
    if not entity_id:
        return False
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        _LOGGER.info("Chime sensor %s unavailable; not chiming", entity_id)
        return False
    return state.state == "on"


def find_coordinator_by_device_id(
    hass: HomeAssistant, device_id: str
) -> PhotoFrameCoordinator | None:
    """Find coordinator matching the device ID.

    Args:
        hass: Home Assistant instance
        device_id: Unique ID of the device (MAC address)

    Returns:
        Matching coordinator or None if not found
    """
    for coord in hass.data.get(DOMAIN, {}).values():
        # Get device ID from config entry
        coord_device_id = coord.entry.data.get("device_id")
        if coord_device_id == device_id:
            _LOGGER.debug(
                "Found matching coordinator for device ID '%s' (host: %s)",
                device_id,
                coord.host,
            )
            return coord

    available_ids = [
        coord.entry.data.get("device_id")
        for coord in hass.data.get(DOMAIN, {}).values()
        if hasattr(coord, "entry")
    ]
    # Info: the notify endpoint needs no auth, so anyone can name any id
    _LOGGER.info(
        "No coordinator found for device ID '%s' (available: %s)",
        _clip(device_id),
        available_ids,
    )
    return None


def _is_local_request(hass: HomeAssistant, request: web.Request) -> bool:
    """Return whether a request came from the local network.

    The same test as Home Assistant's local-only webhooks: a request relayed by
    Home Assistant Cloud is remote, otherwise the client address (as resolved
    through any trusted proxy) must be loopback, private or link-local.
    """
    if is_cloud_connection(hass) or request.remote is None:
        return False
    try:
        return network_util.is_local(ip_address(request.remote))
    except ValueError:
        return False


def find_entry_by_image_token(hass: HomeAssistant, token: str) -> ConfigEntry | None:
    """Return the frame whose image URL carries this token."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        expected = entry.data.get(CONF_IMAGE_TOKEN)
        if expected and hmac.compare_digest(expected.encode(), token.encode()):
            return entry
    return None


class PhotoFrameImageView(HomeAssistantView):
    """View to serve images to the photoframe.

    Each frame fetches IMAGE_ENDPOINT_PATH/<its image token>. Every refusal is
    a plain 404, so the response never tells a caller whether a token exists.
    """

    url = f"{IMAGE_ENDPOINT_PATH}/{{token}}"
    # The bare path is what older releases sent to the frame; it is
    # kept only to log a hint while such a frame waits for its new URL
    extra_urls = [IMAGE_ENDPOINT_PATH]
    name = "api:esp32_photoframe:image"
    requires_auth = False  # Photoframe doesn't support auth; see image_endpoint.py

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the view."""
        self.hass = hass

    async def get(self, request: web.Request, token: str | None = None) -> web.Response:
        """Serve the image of the frame this token belongs to."""
        not_found = web.Response(status=404, text="Not found")

        if not token:
            _LOGGER.info(
                "Image request from %s without a frame token; a frame set up by an "
                "older release gets its new image URL at its next wake",
                request.remote,
            )
            return not_found

        entry = find_entry_by_image_token(self.hass, token)
        if entry is None:
            # Info, not a warning: anyone can send these
            _LOGGER.info("Image request from %s with an unknown token", request.remote)
            return not_found

        options = entry.options or {}
        if not options.get("use_ha_images"):
            _LOGGER.info("Image request for %s while Use HA images is off", entry.title)
            return not_found

        if options.get(CONF_IMAGE_LOCAL_ONLY, True) and not _is_local_request(self.hass, request):
            _LOGGER.warning(
                "Refused an image request for %s from %s, outside the local network. "
                "If this frame reaches Home Assistant through a public address, turn "
                "off 'Serve images to the local network only' in the integration options",
                entry.title,
                request.remote,
            )
            return not_found

        # Get the configured media entity
        media_entity_id = options.get("media_entity_id")

        if not media_entity_id:
            _LOGGER.warning("No media entity configured for PhotoFrame image serving")
            return web.Response(status=404, text="No media entity configured")

        # Get the entity state
        state = self.hass.states.get(media_entity_id)
        if state is None:
            _LOGGER.error("Media entity %s not found", media_entity_id)
            return web.Response(status=404, text=f"Entity {media_entity_id} not found")

        # Handle different entity types
        if state.domain == "camera":
            # Get camera image
            from homeassistant.components.camera import async_get_image

            try:
                image = await async_get_image(self.hass, media_entity_id)
                return _image_response(
                    image.content,
                    image.content_type,
                    request.headers.get("If-None-Match"),
                    should_chime(self.hass, entry),
                )
            except Exception:
                _LOGGER.exception("Error getting image from camera %s", media_entity_id)
                return web.Response(status=500, text="Error getting image")

        elif state.domain == "image":
            # Get image entity's image
            try:
                # Image entities store their image URL in entity_picture attribute
                entity_picture = state.attributes.get("entity_picture")
                if not entity_picture:
                    return web.Response(status=404, text="Image entity has no picture")

                # Fetch the image from the entity_picture URL
                from homeassistant.helpers.aiohttp_client import async_get_clientsession

                session = async_get_clientsession(self.hass)

                # Build full URL if it's a relative path
                if entity_picture.startswith("/"):
                    # It's a local URL, fetch from HA
                    base_url = (
                        self.hass.config.external_url
                        or self.hass.config.internal_url
                        or "http://localhost:8123"
                    )
                    full_url = f"{base_url}{entity_picture}"
                else:
                    full_url = entity_picture

                async with session.get(full_url) as response:
                    if response.status != 200:
                        return web.Response(status=response.status, text="Failed to fetch image")

                    image_data = await response.read()
                    return _image_response(
                        image_data,
                        response.headers.get("Content-Type", "image/jpeg"),
                        request.headers.get("If-None-Match"),
                        should_chime(self.hass, entry),
                    )
            except Exception:
                _LOGGER.exception("Error getting image from entity %s", media_entity_id)
                return web.Response(status=500, text="Error getting image")

        else:
            _LOGGER.error("Entity %s is not a camera or image entity", media_entity_id)
            return web.Response(
                status=400,
                text=f"Entity {media_entity_id} is not a camera or image entity",
            )


class PhotoFrameNotifyView(HomeAssistantView):
    """View to receive simple notification from photoframe to trigger data refresh."""

    url = "/api/esp32_photoframe/notify"
    name = "api:esp32_photoframe:notify"
    requires_auth = False  # Photoframe doesn't support auth

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the view."""
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        """Receive notification from photoframe and trigger coordinator refresh."""
        try:
            # Parse JSON body
            try:
                data = await request.json()
                device_id = data.get("device_id")
                device_name = _clip(data.get("device_name", "Unknown"))
                state = data.get("state", "online")
            except (ValueError, AttributeError) as err:
                # Debug only, like everything a request without a frame's
                # device_id causes: this endpoint needs no auth
                _LOGGER.debug("Failed to parse JSON notification: %s", err)
                return web.Response(status=400, text="Invalid JSON payload")

            # A frame's device_id is its MAC: 12 hex digits
            if not isinstance(device_id, str) or not _DEVICE_ID_RE.fullmatch(device_id):
                _LOGGER.debug("Missing or malformed device_id in notification")
                return web.Response(status=400, text="Missing device_id")

            _LOGGER.info(
                "Received %s notification from device '%s' (ID: %s)",
                _clip(state),
                device_name,
                _clip(device_id),
            )

            # Find the coordinator that matches this device ID
            coordinator = find_coordinator_by_device_id(self.hass, device_id)
            if not coordinator:
                return web.Response(status=404, text="Device not found")

            # Anyone on the network can post this with the frame's MAC. From
            # another address it can't take a queued install, and only marks
            # the frame asleep if a poll then finds it not answering.
            if not coordinator.is_frame_address(request.remote):
                # Until a poll has reached the frame (the first wake after an
                # upgrade) its address isn't known, which is no cause for alarm
                now = time.monotonic()
                entry_id = coordinator.entry.entry_id
                recent = now - _wrong_address_logged.get(entry_id, -_WRONG_ADDRESS_LOG_INTERVAL)
                if coordinator.frame_address and recent >= _WRONG_ADDRESS_LOG_INTERVAL:
                    _wrong_address_logged[entry_id] = now
                    log = _LOGGER.warning
                else:
                    log = _LOGGER.info
                log(
                    "Notification for %s came from %s, not the frame's address; "
                    "checking the frame instead",
                    device_name,
                    request.remote,
                )
                if state == "offline":
                    self.hass.async_create_task(coordinator.async_check_asleep())
                else:
                    self.hass.async_create_task(coordinator.async_request_refresh())
                return web.json_response({"rotate": should_rotate(self.hass, coordinator.entry)})

            online = state not in ("offline", "update")
            if state == "offline":
                # Mark device as offline
                _LOGGER.info("Device %s going offline (deep sleep)", device_name)
                coordinator._device_online = False
                coordinator.async_set_updated_data(coordinator.data)
            elif state == "update":
                # Device has new data - trigger coordinator refresh to fetch updated data
                _LOGGER.info(
                    "Device %s has updates, triggering coordinator refresh",
                    device_name,
                )
                coordinator.mark_online()
                # Push any pending config changes now that the device webserver is up
                self.hass.async_create_task(coordinator.async_push_pending_config())
                # Schedule refresh in background to avoid blocking HTTP response
                self.hass.async_create_task(coordinator.async_request_refresh())
                _LOGGER.info("Coordinator refresh scheduled")
            else:
                # Device is online - push pending config and refresh to pick up
                # any changes the user may have made via the device web UI
                _LOGGER.info("Device %s is online", device_name)
                coordinator.mark_online()
                self.hass.async_create_task(coordinator.async_push_pending_config())
                self.hass.async_create_task(coordinator.async_request_refresh())

            # Answer the device's rotation-gate question (piggybacked on the
            # online notification): { "rotate": true|false }, plus
            # "install_update": true when a queued install is handed over.
            reply = {"rotate": should_rotate(self.hass, coordinator.entry)}
            # A firmware install queued while it slept: the frame runs it during
            # this wake and stays up until it finishes
            if online and coordinator.take_firmware_install_request():
                _LOGGER.info("Asking device %s to install the latest firmware", device_name)
                reply["install_update"] = True
            return web.json_response(reply)
        except Exception:
            _LOGGER.debug("Error processing notification", exc_info=True)
            return web.Response(status=400, text="Invalid notification")


async def async_setup_image_view(hass: HomeAssistant) -> None:
    """Set up the image serving view."""
    hass.http.register_view(PhotoFrameImageView(hass))
    hass.http.register_view(PhotoFrameNotifyView(hass))
    _LOGGER.info("Registered PhotoFrame image serving endpoint at %s", IMAGE_ENDPOINT_PATH)
    _LOGGER.info("Registered PhotoFrame notify endpoint at /api/esp32_photoframe/notify")
