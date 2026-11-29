"""Auto update firmware: a switch on frames that support it, mirrored on the update entity.

The frame reports ``auto_update`` in its config once its firmware can install
its own updates. Older firmware does not, so it must not get the switch, and
its update entity keeps reporting that it does not update itself.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.esp32_photoframe import switch as switch_platform
from custom_components.esp32_photoframe.const import DOMAIN
from custom_components.esp32_photoframe.switch import PhotoFrameAutoUpdateSwitch
from custom_components.esp32_photoframe.update import PhotoFrameFirmwareUpdate


class FakeCoordinator:
    """Just the coordinator surface the switch platform and update entity use."""

    def __init__(self, config):
        self.data = {"config": dict(config)}
        self.device_info = None
        self.has_config_data = bool(config)
        self.pending = set()
        self._listeners = []
        self.async_set_config = AsyncMock(side_effect=self._set_config)

    async def _set_config(self, config):
        self.pending.update(config)
        self.data = {**self.data, "config": {**self.data["config"], **config}}
        self._notify()
        return True

    def is_key_pending(self, key):
        return key in self.pending

    def async_add_listener(self, listener):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def report(self, config):
        """The frame checked in with this config."""
        self.data = {**self.data, "config": dict(config)}
        self.has_config_data = True
        self._notify()

    def _notify(self):
        for listener in list(self._listeners):
            listener()


def _entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="frame", data={})
    entry.add_to_hass(hass)
    return entry


async def _switches(hass, coordinator):
    """Set up the switch platform and return the add-entities callback."""
    entry = _entry(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    add_entities = MagicMock()
    await switch_platform.async_setup_entry(hass, entry, add_entities)
    return add_entities


def _added(add_entities):
    return [entity for call in add_entities.call_args_list for entity in call.args[0]]


async def test_switch_added_when_the_frame_reports_auto_update(hass):
    add_entities = await _switches(hass, FakeCoordinator({"auto_update": False}))

    added = [e for e in _added(add_entities) if isinstance(e, PhotoFrameAutoUpdateSwitch)]
    assert len(added) == 1
    assert added[0].unique_id == "frame_auto_update"
    assert added[0].name == "Auto update firmware"
    assert added[0].entity_category is EntityCategory.CONFIG


async def test_no_switch_on_older_firmware(hass):
    add_entities = await _switches(hass, FakeCoordinator({"deep_sleep_enabled": True}))

    assert not any(isinstance(e, PhotoFrameAutoUpdateSwitch) for e in _added(add_entities))


async def test_switch_added_once_a_sleeping_frame_reports_it(hass):
    coordinator = FakeCoordinator({})  # asleep since Home Assistant started
    add_entities = await _switches(hass, coordinator)
    assert not any(isinstance(e, PhotoFrameAutoUpdateSwitch) for e in _added(add_entities))

    coordinator.report({"auto_update": True})
    coordinator.report({"auto_update": True})  # later check-ins add nothing more

    added = [e for e in _added(add_entities) if isinstance(e, PhotoFrameAutoUpdateSwitch)]
    assert len(added) == 1


@pytest.mark.parametrize(("config", "expected"), [({"auto_update": True}, True), ({}, False)])
async def test_switch_state(hass, config, expected):
    switch = PhotoFrameAutoUpdateSwitch(FakeCoordinator(config), _entry(hass))
    assert switch.is_on is expected


async def test_switch_queues_the_change_like_other_settings(hass):
    coordinator = FakeCoordinator({"auto_update": False})
    switch = PhotoFrameAutoUpdateSwitch(coordinator, _entry(hass))
    assert switch.icon == "mdi:update"

    await switch.async_turn_on()
    coordinator.async_set_config.assert_awaited_once_with({"auto_update": True})
    assert switch.is_on
    # Pending until the frame wakes up and takes it
    assert switch.icon == "mdi:progress-clock"
    assert switch.extra_state_attributes == {"pending_change": True}

    await switch.async_turn_off()
    coordinator.async_set_config.assert_awaited_with({"auto_update": False})
    assert not switch.is_on


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"config": {"auto_update": True}}, True),
        ({"config": {"auto_update": False}}, False),
        ({"config": {}}, False),  # older firmware
        ({}, False),  # config not fetched yet
    ],
)
async def test_update_entity_reports_auto_update(hass, data, expected):
    coordinator = FakeCoordinator({})
    coordinator.data = data
    entity = PhotoFrameFirmwareUpdate(coordinator, _entry(hass))
    assert entity.auto_update is expected
