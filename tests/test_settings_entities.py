"""Switches, numbers, selects, texts and times: what they show and what they send.

Config entities write PATCH /api/config (queued while the frame sleeps);
image-processing entities write the whole processing-settings object.
"""

import re

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.esp32_photoframe.const import (
    API_CONFIG,
    API_PROCESSING_SETTINGS,
    DOMAIN,
    IMAGE_ENDPOINT_PATH,
)
from custom_components.esp32_photoframe.text import mask_image_token
from custom_components.esp32_photoframe.timezones import OPTION_TIMEZONE_NAME


async def _call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


async def _set_config(hass, coordinator, frame, config):
    """The frame reports a new config on its next poll."""
    frame.config.update(config)
    await coordinator.async_refresh()
    await hass.async_block_till_done()


# --- Config-backed entities -------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "service", "entity_id", "data", "sent"),
    [
        ("switch", "turn_off", "switch.frame_auto_rotate", {}, {"auto_rotate": False}),
        ("switch", "turn_on", "switch.frame_deep_sleep", {}, {"deep_sleep_enabled": True}),
        (
            "switch",
            "turn_on",
            "switch.frame_auto_update_firmware",
            {},
            {"auto_update": True},
        ),
        (
            "select",
            "select_option",
            "select.frame_rotation_mode",
            {"option": "url"},
            {"rotation_mode": "url"},
        ),
        (
            "select",
            "select_option",
            "select.frame_display_orientation",
            {"option": "landscape"},
            {"display_orientation": "landscape"},
        ),
        (
            "text",
            "set_value",
            "text.frame_home_assistant_url",
            {"value": "http://ha.local:8123"},
            {"ha_url": "http://ha.local:8123"},
        ),
        (
            "text",
            "set_value",
            "text.frame_ntp_server",
            {"value": "time.example"},
            {"ntp_server": "time.example"},
        ),
        (
            "text",
            "set_value",
            "text.frame_image_url",
            {"value": "http://images.example/other.jpg"},
            {"image_url": "http://images.example/other.jpg"},
        ),
    ],
)
async def test_config_write_reaches_the_awake_frame(
    hass, frame, setup_frame, domain, service, entity_id, data, sent
):
    await _call(hass, domain, service, entity_id, **data)

    assert frame.sent("patch", API_CONFIG) == [sent]
    key, value = next(iter(sent.items()))
    assert frame.config[key] == value
    assert not setup_frame.is_key_pending(key)
    state = hass.states.get(entity_id)
    assert "pending_change" not in state.attributes


async def test_change_while_asleep_waits_for_the_next_wake(hass, frame, notify):
    coordinator = hass.data[DOMAIN]["frame1"]
    await notify("offline")
    frame.unreachable.add("*")

    await _call(hass, "switch", "turn_off", "switch.frame_auto_rotate")

    # Shown at once, flagged as pending, and kept across a restart
    state = hass.states.get("switch.frame_auto_rotate")
    assert state.state == "off"
    assert state.attributes["pending_change"] is True
    assert state.attributes["icon"] == "mdi:progress-clock"
    assert coordinator.entry.data["pending_config_changes"] == {"auto_rotate": False}
    assert frame.config["auto_rotate"] is True

    # The frame wakes and says so: the change goes out
    frame.unreachable.clear()
    await notify("online")

    assert frame.config["auto_rotate"] is False
    assert coordinator.entry.data["pending_config_changes"] == {}
    state = hass.states.get("switch.frame_auto_rotate")
    assert state.state == "off"
    assert "pending_change" not in state.attributes
    assert state.attributes["icon"] == "mdi:rotate-3d-variant"


async def test_rejected_change_raises_and_is_dropped(hass, frame, setup_frame):
    frame.reject["ntp_server"] = "bad server"

    with pytest.raises(HomeAssistantError, match="bad server"):
        await _call(hass, "text", "set_value", "text.frame_ntp_server", value="nope")

    assert not setup_frame.is_key_pending("ntp_server")
    assert frame.config["ntp_server"] == "pool.ntp.org"


@pytest.mark.parametrize(
    ("config", "state", "options"),
    [
        ({"rotation_mode": "sdcard"}, "storage", ["storage", "url"]),  # old firmware's name
        ({"rotation_mode": "url"}, "url", ["storage", "url"]),
    ],
)
async def test_rotation_mode_select(hass, frame, setup_frame, config, state, options):
    await _set_config(hass, setup_frame, frame, config)

    entity = hass.states.get("select.frame_rotation_mode")
    assert entity.state == state
    assert entity.attributes["options"] == options


async def test_rotation_mode_without_storage_offers_url_only(hass, frame, setup_frame):
    frame.system_info.update(sdcard_inserted=False, has_flash_storage=False)
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("select.frame_rotation_mode").attributes["options"] == ["url"]


async def test_config_entities_need_a_known_config(hass, frame, config_entry):
    """After a restart with the frame asleep and nothing cached, they can't be edited."""
    frame.unreachable.add("*")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    for entity_id in (
        "switch.frame_auto_rotate",
        "select.frame_display_orientation",
        "text.frame_ntp_server",
        "button.frame_use_home_assistant_time_zone",
    ):
        assert hass.states.get(entity_id).state == "unavailable", entity_id


# --- Firmware-gated entities ------------------------------------------------


async def test_legacy_sleep_schedule_entities(hass, frame, config_entry):
    frame.config.pop("rotate_cron")
    frame.config.update(
        sleep_schedule_enabled=True, sleep_schedule_start=1350, sleep_schedule_end=420
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("switch.frame_sleep_schedule").state == "on"
    assert hass.states.get("time.frame_sleep_schedule_start").state == "22:30:00"
    assert hass.states.get("time.frame_sleep_schedule_end").state == "07:00:00"
    assert hass.states.get("text.frame_rotation_schedule") is None

    await _call(hass, "time", "set_value", "time.frame_sleep_schedule_start", time="23:15:00")
    await _call(hass, "time", "set_value", "time.frame_sleep_schedule_end", time="06:05:00")
    await _call(hass, "switch", "turn_off", "switch.frame_sleep_schedule")

    assert frame.sent("patch", API_CONFIG) == [
        {"sleep_schedule_start": 23 * 60 + 15},
        {"sleep_schedule_end": 6 * 60 + 5},
        {"sleep_schedule_enabled": False},
    ]


async def test_sleep_schedule_turns_on(hass, frame, config_entry):
    frame.config.update(sleep_schedule_enabled=False)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await _call(hass, "switch", "turn_on", "switch.frame_sleep_schedule")

    assert frame.config["sleep_schedule_enabled"] is True


async def test_gated_entities_go_when_an_ota_drops_the_feature(hass, frame, setup_frame):
    assert hass.states.get("text.frame_rotation_schedule") is not None

    frame.config.pop("rotate_cron")
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert (
        er.async_get(hass).async_get_entity_id("text", DOMAIN, "frame1_rotation_schedule") is None
    )


async def test_static_ip_fields_follow_the_ip_mode(hass, frame, config_entry):
    frame.config.update(
        ip_mode="dhcp",
        static_ip="192.168.1.60",
        static_netmask="255.255.255.0",
        static_gateway="192.168.1.1",
        dns_server="1.1.1.1",
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("select.frame_ip_configuration").state == "dhcp"
    assert hass.states.get("text.frame_static_ip_address").state == "unavailable"
    assert hass.states.get("text.frame_dns_server").state == "1.1.1.1"

    await _call(hass, "select", "select_option", "select.frame_ip_configuration", option="static")

    assert hass.states.get("text.frame_static_ip_address").state == "192.168.1.60"
    assert hass.states.get("text.frame_static_netmask").state == "255.255.255.0"
    assert hass.states.get("text.frame_static_gateway").state == "192.168.1.1"

    await _call(hass, "text", "set_value", "text.frame_static_ip_address", value="192.168.1.61")
    await _call(hass, "text", "set_value", "text.frame_dns_server", value="9.9.9.9")
    assert frame.config["static_ip"] == "192.168.1.61"
    assert frame.config["dns_server"] == "9.9.9.9"


# --- Rotation schedule ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("0 9 1-5; 0 18 0,6", ["0 9 1-5", "0 18 0,6"]),
        ("*/30 * *", ["*/30 * *"]),
        (" 0 8 *;0 20 * ", ["0 8 *", "0 20 *"]),
    ],
)
async def test_rotation_schedule_accepts_cron_rules(hass, frame, setup_frame, value, sent):
    await _call(hass, "text", "set_value", "text.frame_rotation_schedule", value=value)

    assert frame.config["rotate_cron"] == sent
    state = hass.states.get("text.frame_rotation_schedule")
    assert state.state == "; ".join(sent)
    assert state.attributes["rules"] == sent


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (";", "at least one"),
        ("; ".join(["0 * *"] * 8), "At most 7"),
        ("0 " + "1," * 40 + "1 *", "too long"),
        ("0 9", "3-field"),
    ],
)
async def test_rotation_schedule_refuses_bad_rules(hass, frame, setup_frame, value, error):
    entity = hass.data["entity_components"]["text"].get_entity("text.frame_rotation_schedule")

    with pytest.raises(ServiceValidationError, match=error):
        await entity.async_set_value(value)

    assert frame.sent("patch", API_CONFIG) == []


async def test_long_rotation_schedule_is_truncated_in_the_state(hass, frame, setup_frame):
    rules = [f"{m} {h} 0,1,2,3,4,5,6" for m, h in zip(range(10, 17), range(1, 8))] * 2
    await _set_config(hass, setup_frame, frame, {"rotate_cron": rules})

    # The state keeps the whole rules that fit in 255 characters, so it still
    # matches the entity's pattern; the attribute has them all.
    state = hass.states.get("text.frame_rotation_schedule")
    assert state.state == "; ".join(rules[:12])
    assert len(state.state) <= 255
    entity = hass.data["entity_components"]["text"].get_entity("text.frame_rotation_schedule")
    assert re.match(entity.pattern, state.state)
    assert state.attributes["rules"] == rules
    assert state.attributes["truncated"] is True


async def test_a_truncated_rotation_schedule_cannot_be_saved_back(hass, frame, setup_frame):
    rules = [f"{m} {h} 0,1,2,3,4,5,6" for m, h in zip(range(10, 17), range(1, 8))] * 2
    await _set_config(hass, setup_frame, frame, {"rotate_cron": rules})
    shown = hass.states.get("text.frame_rotation_schedule").state
    patches = len(frame.sent("patch", API_CONFIG))

    # Saving the shown (shorter) value, or an edit of it, would drop the
    # hidden rules
    with pytest.raises(ServiceValidationError, match="more than fit here"):
        await hass.services.async_call(
            "text",
            "set_value",
            {"entity_id": "text.frame_rotation_schedule", "value": shown},
            blocking=True,
        )
    assert len(frame.sent("patch", API_CONFIG)) == patches


async def test_rotation_schedule_from_a_single_string(hass, frame, setup_frame):
    await _set_config(hass, setup_frame, frame, {"rotate_cron": "0 12 *"})

    assert hass.states.get("text.frame_rotation_schedule").state == "0 12 *"


# --- Image URL ----------------------------------------------------------------


async def test_image_url_hides_and_restores_the_token(hass, frame, setup_frame):
    url = f"http://192.168.1.10:8123{IMAGE_ENDPOINT_PATH}/SECRETtoken_123"
    await _set_config(hass, setup_frame, frame, {"image_url": url})

    masked = hass.states.get("text.frame_image_url").state
    assert "SECRETtoken_123" not in masked
    assert masked == mask_image_token(url)

    # Saving the masked value back unchanged sends nothing
    await _call(hass, "text", "set_value", "text.frame_image_url", value=masked)
    assert frame.sent("patch", API_CONFIG) == []

    # Changing the host keeps the hidden token
    await _call(
        hass,
        "text",
        "set_value",
        "text.frame_image_url",
        value=masked.replace("192.168.1.10", "ha.local"),
    )
    assert frame.config["image_url"] == url.replace("192.168.1.10", "ha.local")


async def test_image_url_with_a_foreign_hidden_token_is_refused(hass, frame, setup_frame):
    with pytest.raises(ServiceValidationError, match="token is hidden"):
        await _call(
            hass,
            "text",
            "set_value",
            "text.frame_image_url",
            value=f"http://x{IMAGE_ENDPOINT_PATH}/<hidden:deadbeef>",
        )


# --- Time zone ----------------------------------------------------------------


async def test_time_zone_by_name_sends_its_rule(hass, frame, config_entry, setup_frame):
    await _call(hass, "text", "set_value", "text.frame_time_zone", value="europe/berlin")

    assert frame.config["timezone"] == "CET-1CEST,M3.5.0,M10.5.0/3"
    assert config_entry.options[OPTION_TIMEZONE_NAME] == "Europe/Berlin"
    state = hass.states.get("text.frame_time_zone")
    assert state.state == "Europe/Berlin"
    assert state.attributes["posix_rule"] == "CET-1CEST,M3.5.0,M10.5.0/3"


async def test_time_zone_shows_the_remembered_name_of_a_shared_rule(
    hass, frame, config_entry, setup_frame
):
    # Europe/Paris has Berlin's rule; the name set here is the one shown
    await _call(hass, "text", "set_value", "text.frame_time_zone", value="Europe/Paris")

    assert hass.states.get("text.frame_time_zone").state == "Europe/Paris"


async def test_time_zone_accepts_a_posix_rule(hass, frame, config_entry, setup_frame):
    await _call(hass, "text", "set_value", "text.frame_time_zone", value="ABC-5:30")

    assert frame.config["timezone"] == "ABC-5:30"
    assert config_entry.options.get(OPTION_TIMEZONE_NAME, "") == ""
    assert hass.states.get("text.frame_time_zone").state == "ABC-5:30"


async def test_time_zone_refuses_nonsense(hass, frame, setup_frame):
    with pytest.raises(ServiceValidationError, match="Not a known IANA"):
        await _call(hass, "text", "set_value", "text.frame_time_zone", value="Not/A Zone")

    assert frame.sent("patch", API_CONFIG) == []


@pytest.mark.parametrize("stored", ["", None, 42, "X" * 80, "UTC\x01"])
async def test_unusable_stored_time_zone_shows_unknown(hass, frame, setup_frame, stored):
    await _set_config(hass, setup_frame, frame, {"timezone": stored})

    state = hass.states.get("text.frame_time_zone")
    assert state.state == "unknown"
    assert state.attributes["posix_rule"] is None


# --- Home Assistant side selects ---------------------------------------------


async def test_media_source_lists_cameras_and_images(hass, config_entry, setup_frame):
    hass.states.async_set("camera.front", "idle")
    hass.states.async_set("image.snapshot", "2026-01-01")
    hass.states.async_set("sensor.other", "1")
    setup_frame.async_update_listeners()

    state = hass.states.get("select.frame_media_source")
    assert state.state == "None"
    assert state.attributes["options"] == [
        "None",
        "camera.front",
        "image.frame_current_image",
        "image.snapshot",
    ]

    await _call(hass, "select", "select_option", "select.frame_media_source", option="camera.front")
    assert config_entry.options["media_entity_id"] == "camera.front"
    assert hass.states.get("select.frame_media_source").state == "camera.front"

    await _call(hass, "select", "select_option", "select.frame_media_source", option="None")
    assert config_entry.options["media_entity_id"] == ""


async def test_rotate_sensor_lists_binary_sensors(hass, config_entry, setup_frame):
    hass.states.async_set("binary_sensor.someone_home", "on")
    setup_frame.async_update_listeners()

    entity_id = "select.frame_auto_rotate_enabled_sensor"
    assert hass.states.get(entity_id).attributes["options"] == [
        "None",
        "binary_sensor.someone_home",
    ]

    await _call(hass, "select", "select_option", entity_id, option="binary_sensor.someone_home")
    assert config_entry.options["rotate_sensor"] == "binary_sensor.someone_home"
    assert hass.states.get(entity_id).state == "binary_sensor.someone_home"

    await _call(hass, "select", "select_option", entity_id, option="None")
    assert config_entry.options["rotate_sensor"] == ""


async def test_chime_entities_need_a_speaker(hass, setup_frame, frame):
    """A frame reports chime_volume only with a speaker."""
    entity_ids = ("select.frame_chime_sensor", "number.frame_chime_volume")
    registry = er.async_get(hass)
    assert not any(registry.async_get(entity_id) for entity_id in entity_ids)

    await _set_config(hass, setup_frame, frame, {"chime_volume": 70})
    assert hass.states.get("select.frame_chime_sensor").state == "None"
    assert hass.states.get("number.frame_chime_volume").state == "70"

    del frame.config["chime_volume"]
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert not any(registry.async_get(entity_id) for entity_id in entity_ids)


async def test_chime_volume_is_sent_to_the_frame(hass, setup_frame, frame):
    await _set_config(hass, setup_frame, frame, {"chime_volume": 70})

    await _call(hass, "number", "set_value", "number.frame_chime_volume", value=0)
    assert frame.sent("patch", API_CONFIG) == [{"chime_volume": 0}]
    assert hass.states.get("number.frame_chime_volume").state == "0"


async def test_chime_entity_lists_booleans_and_binary_sensors(
    hass, config_entry, setup_frame, frame
):
    await _set_config(hass, setup_frame, frame, {"chime_volume": 70})
    hass.states.async_set("binary_sensor.awake_hours", "on")
    hass.states.async_set("input_boolean.chime", "off")
    hass.states.async_set("switch.lamp", "off")  # not offered
    setup_frame.async_update_listeners()

    entity_id = "select.frame_chime_sensor"
    assert hass.states.get(entity_id).state == "None"
    assert hass.states.get(entity_id).attributes["options"] == [
        "None",
        "binary_sensor.awake_hours",
        "input_boolean.chime",
    ]

    await _call(hass, "select", "select_option", entity_id, option="input_boolean.chime")
    assert config_entry.options["chime_entity"] == "input_boolean.chime"
    assert hass.states.get(entity_id).state == "input_boolean.chime"

    await _call(hass, "select", "select_option", entity_id, option="None")
    assert config_entry.options["chime_entity"] == ""


# --- Image processing settings ----------------------------------------------


@pytest.mark.parametrize(
    ("domain", "service", "entity_id", "data", "change"),
    [
        ("number", "set_value", "number.frame_exposure", {"value": 1.5}, {"exposure": 1.5}),
        ("number", "set_value", "number.frame_saturation", {"value": 0}, {"saturation": 0.0}),
        (
            "switch",
            "turn_off",
            "switch.frame_compress_dynamic_range",
            {},
            {"compressDynamicRange": False},
        ),
        (
            "select",
            "select_option",
            "select.frame_photo_scale_mode",
            {"option": "fit"},
            {"scaleMode": "fit"},
        ),
    ],
)
async def test_processing_write_sends_the_whole_object(
    hass, frame, enable_all_entities, setup_frame, domain, service, entity_id, data, change
):
    before = dict(frame.processing)

    await _call(hass, domain, service, entity_id, **data)

    # The frame replaces the whole object, so everything else goes along
    assert frame.sent("post", API_PROCESSING_SETTINGS) == [{**before, **change}]
    assert setup_frame.data["processing_settings"] == {**before, **change}


async def test_shadow_boost_goes_negative(hass, frame, enable_all_entities, setup_frame):
    # Below 0 compresses the shadows instead of lifting them (esp32-photoframe#117)
    frame.processing["shadowBoost"] = 0.2
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("number.frame_s_curve_shadow_boost").attributes["min"] == -1.0

    await _call(hass, "number", "set_value", "number.frame_s_curve_shadow_boost", value=-0.5)

    assert frame.sent("post", API_PROCESSING_SETTINGS)[-1]["shadowBoost"] == -0.5


async def test_processing_switch_turns_on(hass, frame, enable_all_entities, setup_frame):
    frame.processing["compressDynamicRange"] = False
    await setup_frame.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("switch.frame_compress_dynamic_range").state == "off"

    await _call(hass, "switch", "turn_on", "switch.frame_compress_dynamic_range")

    assert frame.processing["compressDynamicRange"] is True


@pytest.mark.parametrize(
    ("entity_id", "key", "value", "state"),
    [
        ("number.frame_contrast", "contrast", "garbage", "1.0"),  # default on a bad value
        ("number.frame_s_curve_midpoint", "midpoint", 0.4, "0.4"),
        ("number.frame_s_curve_strength", "strength", 0.8, "0.8"),
        ("number.frame_s_curve_shadow_boost", "shadowBoost", 0.1, "0.1"),
        ("number.frame_s_curve_highlight_compress", "highlightCompress", 1.5, "1.5"),
        ("select.frame_dither_algorithm", "ditherAlgorithm", "stucki", "stucki"),
        ("select.frame_tone_mapping", "toneMode", "scurve", "scurve"),
        ("select.frame_color_matching", "colorMethod", "lab", "lab"),
        ("select.frame_fit_background_color", "backgroundColor", "black", "black"),
    ],
)
async def test_processing_values_from_the_frame(
    hass, frame, enable_all_entities, setup_frame, entity_id, key, value, state
):
    # Firmware that doesn't report a field leaves its entity unavailable
    assert hass.states.get(entity_id).state == "unavailable"

    frame.processing[key] = value
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == state


async def test_processing_entities_need_the_frame_awake(hass, frame, enable_all_entities, notify):
    await notify("offline")

    assert hass.states.get("number.frame_exposure").state == "unavailable"
    assert hass.states.get("select.frame_photo_scale_mode").state == "unavailable"
