"""Wake a sleeping frame through a Newbit XY-MBO26A or XY-MBO6BA."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from bleak import BleakClient

WAKE_MODES = ("pulse", "link")
_WAKE_SERVICE = "0000f000-0000-1000-8000-00805f9b34fb"
_WAKE_CHAR = "0000f001-0000-1000-8000-00805f9b34fb"


# Modules being signalled, by address
_waking: set[str] = set()


class WakeOutOfReachError(HomeAssistantError):
    """Nothing was sent: no adapter or proxy can connect to the module."""


class WakeBusyError(HomeAssistantError):
    """Nothing was sent: another wake of the module is under way."""


def valid_mac(mac: object) -> str | None:
    """The address in upper case, or None if it can't be a radio's."""
    if not isinstance(mac, str) or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac):
        return None
    mac = mac.upper()
    return None if mac in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF") else mac


async def _pulse(client: BleakClient) -> None:
    """Release even when the first write failed after reaching the module."""
    service = client.services.get_service(_WAKE_SERVICE)
    io1 = service.get_characteristic(_WAKE_CHAR) if service else None
    if io1 is None:
        raise ValueError("Missing Bluetooth wake characteristic F000/F001")
    response = "write" in io1.properties
    if not response and "write-without-response" not in io1.properties:
        raise ValueError("Bluetooth wake characteristic is not writable")

    async def release() -> None:
        # The press may already have timed out.
        async with asyncio.timeout(2):
            await client.write_gatt_char(io1, b"\x00", response=response)
        if not response:
            # Bleak only queued the release. Let it drain before disconnecting.
            await asyncio.sleep(0.1)

    try:
        async with asyncio.timeout(2):
            await client.write_gatt_char(io1, b"\x01", response=response)
            await asyncio.sleep(0.1)
    finally:
        try:
            await release()
        except (Exception, asyncio.CancelledError):
            # A second release is harmless. Never retry the press.
            await release()
            raise


async def async_ble_wake(hass: HomeAssistant, address: str, mode: str = "pulse") -> None:
    """Use HA's local adapter or an active proxy without initiating a scan."""
    if mode not in WAKE_MODES:
        raise HomeAssistantError("Unsupported Bluetooth wake mode")
    if address in _waking:
        raise WakeBusyError("Bluetooth wake is already in progress")
    _waking.add(address)
    try:
        await _wake(hass, address, mode)
    finally:
        _waking.discard(address)


async def _wake(hass: HomeAssistant, address: str, mode: str) -> None:
    if "bluetooth" not in hass.config.components:
        raise WakeOutOfReachError("Set up the Home Assistant Bluetooth integration first")

    # Load HA's proxy-aware Bleak client only after Bluetooth has started.
    from bleak import BleakClient
    from bleak_retry_connector import establish_connection
    from homeassistant.components.bluetooth import async_ble_device_from_address

    device = async_ble_device_from_address(hass, address, connectable=True)
    if device is None:
        raise WakeOutOfReachError(
            f"Bluetooth wake module {address} is out of range of a connectable adapter or proxy"
        )

    try:
        # LINK can fire before discovery fails. The retry connector can retry
        # transient failures even with max_attempts=1.
        if mode == "link":
            client = BleakClient(device)
        else:
            client = await establish_connection(BleakClient, device, name=f"PhotoFrame ({address})")
        try:
            if mode == "link":
                async with asyncio.timeout(15):
                    await client.connect()
                await asyncio.sleep(0.2)
            else:
                await _pulse(client)
        finally:
            async with asyncio.timeout(5):
                await client.disconnect()
    except Exception as err:
        raise HomeAssistantError(f"Bluetooth wake failed for {address}: {err}") from err
