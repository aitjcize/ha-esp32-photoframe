"""Firmware with per-schedule rotation settings (rotate_schedules, #180).

The older device-wide keys (rotation_mode, image_url, rotate_cron) alone set
every schedule on such a frame, so the integration's edits go to the first
schedule (or the ones it names) as a rotate_schedules write instead. Each
entry carries only id, cron and what changed: the frame keeps the rest,
tokens included, which never leave it.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.esp32_photoframe.const import (
    API_CONFIG,
    CONF_IMAGE_TOKEN,
    CONF_PREVIOUS_IMAGE_URL,
    IMAGE_ENDPOINT_PATH,
)
from custom_components.esp32_photoframe.coordinator import PhotoFrameCoordinator
from custom_components.esp32_photoframe.text import mask_image_token

HA = "http://192.168.1.10:8123"
TOKEN_URL = f"{HA}{IMAGE_ENDPOINT_PATH}/tok"
S1, S2, S3 = "11111111", "22222222", "33333333"


def _schedule(schedule_id, cron, source, url, token):
    return {
        "id": schedule_id,
        "cron": cron,
        "source": source,
        "order": "random",
        "url": url,
        "access_token": token,
        "http_header_key": "X-Key",
        "http_header_value": f"header-{token}",
        "save_downloaded_images": False,
        "manage_config": False,
    }


def _use_schedules(frame, *schedules):
    """The frame runs firmware with rotate_schedules."""
    schedules = list(schedules) or [
        _schedule(S1, ["0 */6 *"], "storage", "http://images.example/photo.jpg", "secret-1"),
        _schedule(S2, ["0 9 1-5"], "url", "https://photos.example/next.jpg", "secret-2"),
    ]
    frame.config.update(
        {
            "rotate_schedules": schedules,
            "rotation_mode": schedules[0]["source"],
            "image_url": schedules[0]["url"],
            "access_token": schedules[0]["access_token"],
            "http_header_value": schedules[0]["http_header_value"],
            "rotate_cron": [rule for s in schedules for rule in s["cron"]],
        }
    )


def _by_id(frame):
    return {s["id"]: s for s in frame.config["rotate_schedules"]}


def _no_secrets(sent):
    return "secret" not in repr(sent) and "header-" not in repr(sent)


async def _call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


@pytest.fixture
def two_schedules(hass, frame, config_entry):
    """The frame has two schedules; the entry has an image token."""
    _use_schedules(frame)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_IMAGE_TOKEN: "tok"}
    )


@pytest.fixture
async def schedule_frame(two_schedules, setup_frame):
    """The integration set up against a frame with two schedules."""
    return setup_frame


# --- Edits from the entities --------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "entity_id", "data", "field", "value"),
    [
        ("select", "select.frame_rotation_mode", {"option": "url"}, "source", "url"),
        (
            "text",
            "text.frame_image_url",
            {"value": "http://images.example/other.jpg"},
            "url",
            "http://images.example/other.jpg",
        ),
        (
            "text",
            "text.frame_rotation_schedule",
            {"value": "0 8 *; 0 20 *"},
            "cron",
            ["0 8 *", "0 20 *"],
        ),
    ],
)
async def test_entity_edits_change_only_the_first_schedule(
    hass, frame, schedule_frame, domain, entity_id, data, field, value
):
    await _call(
        hass, domain, "select_option" if domain == "select" else "set_value", entity_id, **data
    )

    sent = frame.sent("patch", API_CONFIG)
    assert sent == [
        {
            "rotate_schedules": [
                {"id": S1, "cron": ["0 */6 *"], field: value},
                {"id": S2, "cron": ["0 9 1-5"]},
            ]
        }
    ]
    assert _no_secrets(sent)
    schedules = _by_id(frame)
    assert schedules[S1][field] == value
    # The second schedule keeps its own settings, and both their tokens
    assert schedules[S2]["source"] == "url"
    assert schedules[S2]["url"] == "https://photos.example/next.jpg"
    assert schedules[S2]["cron"] == ["0 9 1-5"]
    assert schedules[S1]["access_token"] == "secret-1"
    assert schedules[S2]["access_token"] == "secret-2"


async def test_storage_is_sent_for_the_old_storage_name(hass, frame, schedule_frame):
    _use_schedules(
        frame,
        _schedule(S1, ["0 */6 *"], "url", "http://images.example/photo.jpg", "secret-1"),
    )
    await schedule_frame.async_refresh()

    await schedule_frame.async_set_config({"rotation_mode": "sdcard"})

    assert frame.sent("patch", API_CONFIG)[-1] == {
        "rotate_schedules": [{"id": S1, "cron": ["0 */6 *"], "source": "storage"}]
    }


async def test_schedule_ids_pick_the_schedules(hass, frame, schedule_frame):
    await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"}, [S2])

    assert frame.sent("patch", API_CONFIG) == [
        {
            "rotate_schedules": [
                {"id": S1, "cron": ["0 */6 *"]},
                {"id": S2, "cron": ["0 9 1-5"], "url": "http://x.example/a.jpg"},
            ]
        }
    ]
    assert _by_id(frame)[S1]["url"] == "http://images.example/photo.jpg"


async def test_unknown_schedule_ids_change_nothing(hass, frame, schedule_frame):
    await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"}, ["deadbeef"])

    assert frame.sent("patch", API_CONFIG) == []
    assert not schedule_frame.is_key_pending("image_url")


async def test_other_keys_go_out_beside_the_schedules(hass, frame, schedule_frame):
    await schedule_frame.async_set_config(
        {"image_url": "http://x.example/a.jpg", "auto_rotate": False}
    )

    sent = frame.sent("patch", API_CONFIG)[-1]
    assert sent["auto_rotate"] is False
    assert "image_url" not in sent
    assert frame.config["auto_rotate"] is False


# --- Queued while the frame sleeps -------------------------------------------


async def test_queued_edits_add_up_per_schedule(hass, frame, schedule_frame, notify):
    await notify("offline")
    frame.unreachable.add("*")

    await _call(hass, "select", "select_option", "select.frame_rotation_mode", option="url")
    await _call(hass, "text", "set_value", "text.frame_image_url", value="http://x.example/a.jpg")
    await schedule_frame.async_set_config({"rotate_cron": ["0 7 *"]}, [S2])

    # Pending per field: the rotation mode and the URL, not the schedule text
    assert schedule_frame.is_key_pending("rotation_mode")
    assert schedule_frame.is_key_pending("image_url")
    assert not schedule_frame.is_key_pending("auto_rotate")
    # What the entities show is the frame's schedules with the edits on top
    assert hass.states.get("select.frame_rotation_mode").state == "url"
    assert hass.states.get("text.frame_image_url").state == "http://x.example/a.jpg"
    assert hass.states.get("text.frame_rotation_schedule").state == "0 */6 *"
    assert schedule_frame.schedules[1]["url"] == "https://photos.example/next.jpg"
    assert schedule_frame.data["config"]["rotate_cron"] == ["0 */6 *", "0 7 *"]
    pending = schedule_frame.entry.data["pending_config_changes"]
    assert _no_secrets(pending)

    frame.unreachable.clear()
    await notify("online")

    assert frame.sent("patch", API_CONFIG)[0] == {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "source": "url", "url": "http://x.example/a.jpg"},
            {"id": S2, "cron": ["0 7 *"]},
        ]
    }
    assert _by_id(frame)[S2]["url"] == "https://photos.example/next.jpg"
    assert not schedule_frame.is_key_pending("rotation_mode")


async def test_rotation_schedule_is_pending_only_for_a_cron_change(
    hass, frame, schedule_frame, notify
):
    await notify("offline")
    frame.unreachable.add("*")

    await _call(hass, "text", "set_value", "text.frame_rotation_schedule", value="0 8 *")

    assert schedule_frame.is_key_pending("rotate_cron")
    assert not schedule_frame.is_key_pending("rotation_mode")
    assert hass.states.get("text.frame_rotation_schedule").attributes["pending_change"]


async def test_a_queued_edit_goes_out_against_the_frames_schedules_then(
    hass, frame, schedule_frame, notify
):
    await notify("offline")
    frame.unreachable.add("*")
    await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"})

    # Meanwhile the frame's own web UI changed schedule 2 and added a third
    schedules = frame.config["rotate_schedules"]
    schedules[1]["cron"] = ["0 10 *"]
    third = _schedule(S3, ["0 22 *"], "url", "https://late.example/x.jpg", "secret-3")
    _use_schedules(frame, *schedules, third)
    frame.unreachable.clear()
    await notify("online")

    assert frame.sent("patch", API_CONFIG)[0] == {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "url": "http://x.example/a.jpg"},
            {"id": S2, "cron": ["0 10 *"]},
            {"id": S3, "cron": ["0 22 *"]},
        ]
    }
    assert [s["id"] for s in frame.config["rotate_schedules"]] == [S1, S2, S3]


async def test_schedule_changes_wait_while_the_frame_config_is_unreadable(
    hass, frame, schedule_frame, notify
):
    await notify("offline")
    frame.unreachable.add("*")
    await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"})
    frame.unreachable.clear()
    frame.status[("get", API_CONFIG)] = 500

    assert not await schedule_frame.async_push_pending_config()

    assert frame.sent("patch", API_CONFIG) == []
    assert schedule_frame.is_key_pending("image_url")


async def test_older_keys_queued_for_older_firmware_go_to_the_first_schedule(
    hass, frame, config_entry
):
    _use_schedules(frame)
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, "pending_config_changes": {"rotation_mode": "url"}},
    )
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert frame.sent("patch", API_CONFIG) == [
        {
            "rotate_schedules": [
                {"id": S1, "cron": ["0 */6 *"], "source": "url"},
                {"id": S2, "cron": ["0 9 1-5"]},
            ]
        }
    ]
    assert _by_id(frame)[S2]["source"] == "url"
    assert _by_id(frame)[S1]["source"] == "url"


async def test_older_keys_queued_before_go_out_against_the_frames_schedules_then(
    hass, frame, schedule_frame, config_entry, notify
):
    # An entry from an earlier release: schedules cached, an older key queued
    await notify("offline")
    schedule_frame._pending_config_changes = {"image_url": "http://x.example/a.jpg"}
    # Meanwhile the frame's own web UI added a schedule
    third = _schedule(S3, ["0 22 *"], "url", "https://late.example/x.jpg", "secret-3")
    _use_schedules(frame, *frame.config["rotate_schedules"], third)

    await notify("online")

    assert frame.sent("patch", API_CONFIG)[0] == {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "url": "http://x.example/a.jpg"},
            {"id": S2, "cron": ["0 9 1-5"]},
            {"id": S3, "cron": ["0 22 *"]},
        ]
    }


async def test_a_new_edit_wins_over_an_older_key_queued_before(hass, frame, schedule_frame, notify):
    await notify("offline")
    frame.unreachable.add("*")
    schedule_frame._pending_config_changes = {"image_url": "http://old.example/a.jpg"}

    await schedule_frame.async_set_config({"image_url": "http://new.example/b.jpg"})
    frame.unreachable.clear()
    await notify("online")

    assert _by_id(frame)[S1]["url"] == "http://new.example/b.jpg"
    assert all("image_url" not in body for body in frame.sent("patch", API_CONFIG))


async def test_schedule_changes_for_a_frame_without_schedules_are_dropped(
    hass, frame, config_entry, caplog
):
    pending = {"rotate_schedules": [{"id": S1, "source": "url"}], "auto_rotate": False}
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "pending_config_changes": pending}
    )
    coordinator = PhotoFrameCoordinator(hass, config_entry)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert frame.sent("patch", API_CONFIG) == [{"auto_rotate": False}]
    assert "no longer has rotate_schedules" in caplog.text


async def test_a_push_keeps_the_schedules_whole(hass, frame, schedule_frame):
    with patch.object(schedule_frame, "async_request_refresh", AsyncMock()):
        await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"})

    # Before the frame is read again, the schedules keep what wasn't sent
    first, second = schedule_frame.schedules
    assert first["url"] == "http://x.example/a.jpg"
    assert first["source"] == "storage"
    assert second["url"] == "https://photos.example/next.jpg"
    assert schedule_frame.data["config"]["image_url"] == "http://x.example/a.jpg"


async def test_a_refused_batch_retries_the_schedules_whole(hass, frame, schedule_frame):
    frame.reject["timezone"] = "invalid timezone"

    with (
        patch.object(schedule_frame, "async_request_refresh", AsyncMock()),
        pytest.raises(HomeAssistantError, match="invalid timezone"),
    ):
        await schedule_frame.async_set_config(
            {"timezone": "garbage", "image_url": "http://x.example/a.jpg"}
        )
    # Taken alone, it keeps the schedules whole until the frame is read again
    assert schedule_frame.schedules[1]["url"] == "https://photos.example/next.jpg"

    sent = frame.sent("patch", API_CONFIG)
    write = {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "url": "http://x.example/a.jpg"},
            {"id": S2, "cron": ["0 9 1-5"]},
        ]
    }
    # Never an older key alone, which would set every schedule
    assert write in sent
    assert all("image_url" not in body for body in sent)
    assert _by_id(frame)[S2]["url"] == "https://photos.example/next.jpg"
    assert _by_id(frame)[S1]["url"] == "http://x.example/a.jpg"


async def test_a_bad_schedule_change_drops_only_itself(hass, frame, schedule_frame, notify):
    await notify("offline")
    frame.unreachable.add("*")
    await schedule_frame.async_set_config({"rotate_cron": ["99 8 *"]})
    await schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"})
    await schedule_frame.async_set_config({"rotation_mode": "url"}, [S2])
    frame.unreachable.clear()
    frame.bad_rules.add("99 8 *")

    with patch.object(schedule_frame, "async_request_refresh", AsyncMock()):
        await schedule_frame.async_push_pending_config()

    # The batch is refused; each change retried alone, the valid ones land
    first, second = _by_id(frame).values()
    assert first["url"] == "http://x.example/a.jpg"
    assert first["cron"] == ["0 */6 *"]
    assert second["source"] == "url"
    assert schedule_frame._last_rejection == "invalid cron rule"
    assert "rotate_schedules" not in schedule_frame._pending_config_changes
    assert schedule_frame.schedules[0]["url"] == "http://x.example/a.jpg"
    assert _no_secrets(frame.sent("patch", API_CONFIG))


async def test_a_schedule_change_the_frame_cannot_take_now_stays(hass, frame, schedule_frame):
    schedule_frame._pending_config_changes = {
        "rotate_schedules": [
            {"id": S1, "url": "http://x.example/a.jpg"},
            {"id": "gone", "url": "x"},
        ]
    }
    frame.status[("patch", API_CONFIG)] = 503

    await schedule_frame._push_schedule_changes_individually()

    # Busy: kept for later; a schedule the frame no longer has: dropped
    assert schedule_frame._pending_config_changes == {
        "rotate_schedules": [{"id": S1, "url": "http://x.example/a.jpg"}]
    }


async def test_concurrent_schedule_writes_both_land(hass, frame, schedule_frame):
    # The URL write is slow; the cron write made meanwhile must not be undone
    # nor be cleared from the queue by the URL write's success
    frame.patch_delays = [0.05]

    await asyncio.gather(
        schedule_frame.async_set_config({"image_url": "http://x.example/a.jpg"}),
        schedule_frame.async_set_config({"rotate_cron": ["0 8 *"]}),
    )
    await hass.async_block_till_done()

    first = _by_id(frame)[S1]
    assert first["url"] == "http://x.example/a.jpg"
    assert first["cron"] == ["0 8 *"]
    assert "rotate_schedules" not in schedule_frame._pending_config_changes


async def test_a_partly_cleared_schedule_change_is_saved(hass, frame, config_entry):
    queued = {"rotate_schedules": [{"id": S1, "cron": ["99 8 *"], "url": "http://x.example/a.jpg"}]}
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "pending_config_changes": queued}
    )
    # After a restart, the queue is read back from the entry
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    update = hass.config_entries.async_update_entry
    saved = []

    def record(entry, **kwargs):
        saved.append(update(entry, **kwargs))
        return saved[-1]

    coordinator._drop_schedule_change(S1, "cron", ["99 8 *"])
    with patch.object(hass.config_entries, "async_update_entry", side_effect=record):
        coordinator._save_pending_config()

    # A real change for Home Assistant to write out, not the entry edited in place
    assert saved == [True]
    assert config_entry.data["pending_config_changes"] == {
        "rotate_schedules": [{"id": S1, "url": "http://x.example/a.jpg"}]
    }


# --- Cached config -------------------------------------------------------------


async def test_cached_config_keeps_no_token_of_any_schedule(hass, frame, schedule_frame):
    cached = schedule_frame.entry.data["cached_config"]

    assert "access_token" not in cached
    for schedule in cached["rotate_schedules"]:
        assert "access_token" not in schedule
        assert "http_header_value" not in schedule
        assert schedule["url"]
    assert _no_secrets(cached)


async def test_after_a_restart_an_edit_keeps_the_frames_tokens(
    hass, frame, schedule_frame, config_entry
):
    # HA restarts while the frame sleeps: only the cached config is known
    frame.unreachable.add("*")
    coordinator = PhotoFrameCoordinator(hass, config_entry)
    assert coordinator.schedules[1]["url"] == "https://photos.example/next.jpg"

    await coordinator.async_set_config({"image_url": "http://x.example/a.jpg"})
    frame.unreachable.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    sent = frame.sent("patch", API_CONFIG)
    assert sent and _no_secrets(sent)
    assert _by_id(frame)[S1]["access_token"] == "secret-1"
    assert _by_id(frame)[S2]["access_token"] == "secret-2"


# --- Rotation schedule entity ------------------------------------------------


async def test_rotation_schedule_shows_the_first_and_lists_every_schedule(
    hass, frame, schedule_frame
):
    frame.config["rotate_schedules"][1]["url"] = TOKEN_URL
    await schedule_frame.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get("text.frame_rotation_schedule")
    assert state.state == "0 */6 *"
    assert state.attributes["rules"] == ["0 */6 *"]
    assert state.attributes["schedules"] == [
        {
            "id": S1,
            "cron": ["0 */6 *"],
            "source": "storage",
            "url": "http://images.example/photo.jpg",
        },
        {"id": S2, "cron": ["0 9 1-5"], "source": "url", "url": mask_image_token(TOKEN_URL)},
    ]
    assert "/tok" not in repr(state.attributes)


async def test_rotation_schedule_on_older_firmware_lists_no_schedules(hass, frame, setup_frame):
    state = hass.states.get("text.frame_rotation_schedule")
    assert state.state == "0 */6 *"
    assert "schedules" not in state.attributes


async def test_older_firmware_gets_the_older_keys(hass, frame, setup_frame):
    # Schedule ids mean nothing to a frame without schedules
    await setup_frame.async_set_config({"image_url": "http://x.example/a.jpg"}, [S2])

    assert frame.sent("patch", API_CONFIG) == [{"image_url": "http://x.example/a.jpg"}]
    assert setup_frame.schedules is None


# --- Use HA images -------------------------------------------------------------


async def test_ha_images_on_sets_the_first_schedule(hass, frame, schedule_frame, config_entry):
    await _call(hass, "switch", "turn_on", "switch.frame_use_ha_images")

    assert frame.sent("patch", API_CONFIG)[-1] == {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "url": TOKEN_URL},
            {"id": S2, "cron": ["0 9 1-5"]},
        ]
    }
    assert config_entry.options[CONF_PREVIOUS_IMAGE_URL] == "http://images.example/photo.jpg"


@pytest.mark.parametrize("source", ["url", "storage"])
async def test_ha_images_on_and_off_follow_the_ha_schedules(
    hass, frame, schedule_frame, config_entry, source
):
    # A schedule on storage keeps its URL too; it's moved like the others
    frame.config["rotate_schedules"][1].update(url=TOKEN_URL, source=source)
    await schedule_frame.async_refresh()
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_PREVIOUS_IMAGE_URL: "http://own/b.jpg"}
    )

    # The schedule already on HA images is the one that gets the HA URL, and
    # the URL saved when it went there is kept (not schedule 1's)
    await _call(hass, "switch", "turn_on", "switch.frame_use_ha_images")
    assert frame.sent("patch", API_CONFIG)[-1]["rotate_schedules"] == [
        {"id": S1, "cron": ["0 */6 *"]},
        {"id": S2, "cron": ["0 9 1-5"], "url": TOKEN_URL},
    ]
    assert config_entry.options[CONF_PREVIOUS_IMAGE_URL] == "http://own/b.jpg"

    # And turning it off gives that schedule its own URL back
    await _call(hass, "switch", "turn_off", "switch.frame_use_ha_images")
    assert frame.sent("patch", API_CONFIG)[-1]["rotate_schedules"] == [
        {"id": S1, "cron": ["0 */6 *"]},
        {"id": S2, "cron": ["0 9 1-5"], "url": "http://own/b.jpg"},
    ]
    assert _by_id(frame)[S1]["url"] == "http://images.example/photo.jpg"


async def test_ha_images_off_leaves_schedules_the_user_pointed_elsewhere(
    hass, frame, schedule_frame
):
    await _call(hass, "switch", "turn_off", "switch.frame_use_ha_images")

    assert frame.sent("patch", API_CONFIG) == []


async def test_one_refused_move_does_not_hold_back_the_others(hass, frame, config_entry):
    _use_schedules(
        frame,
        _schedule(S1, ["0 */6 *"], "url", f"http://far.example{IMAGE_ENDPOINT_PATH}", ""),
        _schedule(S2, ["0 9 1-5"], "url", f"{HA}{IMAGE_ENDPOINT_PATH}", ""),
    )
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_IMAGE_TOKEN: "tok"},
        options={"use_ha_images": True},
    )
    # The frame refuses the first schedule's new URL (say, too long)
    refused = f"http://far.example{IMAGE_ENDPOINT_PATH}/tok"
    original = frame._patch_api_config

    def patch_config(method, url, data):
        if any(s.get("url") == refused for s in data.get("rotate_schedules", [])):
            return frame._reply(method, url, status=400, json={"message": "URL too long"})
        return original(method, url, data)

    frame._patch_api_config = patch_config

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert _by_id(frame)[S2]["url"] == TOKEN_URL
    assert _by_id(frame)[S1]["url"] == f"http://far.example{IMAGE_ENDPOINT_PATH}"


async def test_every_ha_schedule_moves_to_the_token_url(hass, frame, config_entry):
    legacy = f"{HA}{IMAGE_ENDPOINT_PATH}"
    _use_schedules(
        frame,
        _schedule(S1, ["0 */6 *"], "url", legacy, ""),
        _schedule(S2, ["0 9 1-5"], "url", "https://photos.example/next.jpg", "secret-2"),
        _schedule(S3, ["0 22 *"], "storage", f"{legacy}/old-token", ""),
    )
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_IMAGE_TOKEN: "tok"},
        options={"use_ha_images": True},
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # Both of the integration's schedules, in one write; the user's stays
    assert frame.sent("patch", API_CONFIG)[0] == {
        "rotate_schedules": [
            {"id": S1, "cron": ["0 */6 *"], "url": TOKEN_URL},
            {"id": S2, "cron": ["0 9 1-5"]},
            {"id": S3, "cron": ["0 22 *"], "url": TOKEN_URL},
        ]
    }
    assert _by_id(frame)[S2]["url"] == "https://photos.example/next.jpg"
