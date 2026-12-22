"""The frame's KEY button: a long press reported to the notify endpoint."""

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from .conftest import DEVICE_ID

KEY = "event.frame_key"


async def test_a_long_press_fires_the_key_event(hass, notify):
    state = hass.states.get(KEY)
    assert state.state == STATE_UNKNOWN
    assert state.attributes["device_class"] == "button"
    assert state.attributes["event_types"] == ["long_press"]

    reply = await notify("key_long_press")

    assert reply == {"rotate": True}
    state = hass.states.get(KEY)
    assert state.attributes["event_type"] == "long_press"
    first = state.state

    await notify("key_long_press")
    assert hass.states.get(KEY).state != first  # every press is a new event


async def test_a_long_press_leaves_the_online_state_alone(hass, notify, setup_frame):
    await notify("offline")
    assert setup_frame.reported_asleep

    await notify("key_long_press")

    assert setup_frame.reported_asleep


async def test_a_long_press_from_another_address_is_ignored(
    hass, hass_client_no_auth, frame, setup_frame, caplog
):
    frame.system_info["ip"] = "192.168.1.77"  # not where the test client posts from
    await setup_frame.async_refresh()
    client = await hass_client_no_auth()

    resp = await client.post(
        "/api/esp32_photoframe/notify",
        json={"device_id": DEVICE_ID, "device_name": "Frame", "state": "key_long_press"},
    )
    await hass.async_block_till_done()

    assert await resp.json() == {"rotate": True}
    assert hass.states.get(KEY).state == STATE_UNKNOWN
    assert "not the frame's address; ignored" in caplog.text


async def test_the_key_stays_available_while_the_frame_sleeps(hass, frame, setup_frame):
    frame.unreachable.add("*")
    await setup_frame.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(KEY).state != STATE_UNAVAILABLE
