<h1 align="center">
  <img src="https://raw.githubusercontent.com/aitjcize/ha-esp32-photoframe/main/custom_components/esp32_photoframe/brand/icon.png" alt="" width="96"><br>
  ESP32 PhotoFrame for Home Assistant
</h1>

<p align="center">
  <strong>Your e-paper photo frames, in Home Assistant.</strong>
</p>

<p align="center">
  <a href="https://github.com/aitjcize/ha-esp32-photoframe/releases/latest"><img src="https://img.shields.io/github/v/release/aitjcize/ha-esp32-photoframe?label=release" alt="Latest release"></a>
</p>

<p align="center">
  <a href="https://github.com/aitjcize/esp32-photoframe"><strong>Main project</strong></a> ·
  <a href="https://aitjcize.github.io/esp32-photoframe/"><strong>Website</strong></a> ·
  <a href="https://github.com/aitjcize/esp32-photoframe-server"><strong>Server</strong></a> ·
  <a href="https://github.com/aitjcize/esp32-photoframe-app"><strong>App</strong></a>
</p>

---

This integration connects photo frames running the [ESP32 PhotoFrame](https://github.com/aitjcize/esp32-photoframe) firmware to Home Assistant. Put the front door camera on the frame in the hallway, let the pictures rotate only while somebody is home, and get a warning when a battery runs low. It works with every [supported frame](https://github.com/aitjcize/esp32-photoframe#supported-hardware), in color or grayscale.

## What it does

- **Shows Home Assistant's pictures** on a frame: any camera or image entity, on a schedule or from an automation.
- **Tells you how the frame is doing**: battery level and voltage, whether it is online, and temperature and humidity on frames that measure them.
- **Changes its settings**: rotation schedule, deep sleep, picture colors, network and more, as ordinary entities.
- **Wakes it over Bluetooth** on frames that support it, and **updates its firmware**.

## Install

1. In [HACS](https://hacs.xyz), open **⋮ → Custom repositories** and add `https://github.com/aitjcize/ha-esp32-photoframe` as an **Integration**.
2. Find **ESP32 PhotoFrame** in HACS and download it.
3. Restart Home Assistant.

Without HACS, copy `custom_components/esp32_photoframe` into your Home Assistant's `custom_components` folder and restart.

## Add your frame

1. Wake the frame. Its wake button is in [this list](https://github.com/aitjcize/esp32-photoframe#buttons).
2. Go to **Settings → Devices & services → Add integration** and choose **ESP32 PhotoFrame**.
3. Enter the frame's address (`photoframe.local` unless you changed it). If its web interface has a password, enter that as the **Frame password**, too (needs firmware newer than v2.18.0).

To set, change or clear the password later, click **Configure** on the integration.

## Show a camera or image on the frame

1. Choose a camera or image entity with **Media source**.
2. Set **Rotation mode** to **url**.
3. Turn on **Use HA images**. The frame now fetches its pictures from Home Assistant; turning it off brings back the address it used before.

To show a picture right away, use the [`display_image`](#esp32_photoframedisplay_image) action.

The frame can't log in to Home Assistant, so it gets an address with a random token of its own, which keeps your pictures private. By default Home Assistant also answers only your local network. If the frame reaches it from outside, for example through Home Assistant Cloud, turn off **Serve images to the local network only** in the integration's options.

## Entities

The most useful ones. The frame's device page shows them all.

| Entity | What it does |
| --- | --- |
| **Auto rotate** | Changes the picture on a schedule |
| **Rotation schedule** | When, as cron rules: `minute hour day-of-week`, several separated by `;`. `0 9 1-5; 0 18 0,6` is 9 am on weekdays and 6 pm on weekends |
| **Time zone** | The zone of the schedule, such as `Europe/Berlin`, or a POSIX TZ rule. **Use Home Assistant time zone** copies it from here |
| **Auto rotate enabled sensor** | Rotates only while a binary sensor is on, for example when somebody is home. For several conditions, use a template sensor |
| **Rotation mode** | Pictures from the frame's own storage, or from an address |
| **Rotate image** | Shows the next picture now |
| **Current image** | The picture on the frame |
| **Deep sleep** | Sleeps between pictures to save the battery |
| **Battery level**, **Battery voltage** | The last values the frame reported |
| **Firmware**, **Release channel** | See [Firmware updates](#firmware-updates) |

**About sleeping frames:** a frame in deep sleep is only reachable while it is awake. Its sensors keep the last values until then, and settings you change here wait until it wakes.

## Firmware updates

On frames that report a release channel, choose **stable** or **dev** in
**Release channel**. Dev builds may be unstable. The **Auto update firmware**
switch follows the selected channel. A channel change clears the previous
offer. While the frame is awake, use **Check for firmware updates** to
refresh the offer and **Firmware** to install it.

If the frame sleeps, the selector shows the queued choice. Its
`reported_channel` attribute shows the last confirmed value and `pending`
stays true until the frame accepts the change. Channel changes and queued
installs survive a Home Assistant restart. Changing channels cancels a
queued install. If the offer changes, check again before installing.

## Wake via Bluetooth

A Bloomin8 Canvas 13.3" Gen 2 needs no settings: the button appears once
Home Assistant has reached the frame while it is awake. On other supported
boards, enable Bluetooth wake in the frame's web interface. Choose the wired
wake pin, enter the module's Bluetooth MAC address and select the mode that
matches your wiring.

- **Pulse (Newbit XY-MBO26A)** writes `01` then `00` to F001 about 100 ms
  apart. Frames without a mode setting use Pulse.
- **Link (Newbit XY-MBO6BA)** connects for about 200 ms and disconnects
  without sending data. Any Bluetooth connection to the module can wake
  the frame, including a connection from another device.

Set up Home Assistant's Bluetooth integration with a local adapter or a
Bluetooth proxy that supports active connections within range of the module.
After saving the settings, press **Refresh status** while the frame is awake.
Home Assistant remembers the address and mode through deep sleep and restarts.
Refresh again after changing or disabling the module.

Press **Wake via Bluetooth** or use the `button.press` action in an automation.
The button can't confirm that the frame woke up.
Wait for the frame to reconnect to Wi-Fi before sending an image or rotating.

## Actions

For automations and scripts.

### `esp32_photoframe.rotate`

Show the next picture, like the frame's rotate button:

```yaml
action: esp32_photoframe.rotate
```

### `esp32_photoframe.display_image`

Display an image from a camera or image entity:

```yaml
action: esp32_photoframe.display_image
data:
  entity_id: camera.front_door
```

### `esp32_photoframe.wake`

Wake a frame through a Bluetooth adapter or proxy, by the address of its radio
or wake module. The [photo frame server](https://github.com/aitjcize/esp32-photoframe-server)
uses this to wake frames before it sends them a photo. In automations, press
the frame's **Wake via Bluetooth** button instead.

```yaml
action: esp32_photoframe.wake
data:
  mac: "AA:BB:CC:DD:EE:01"
  mode: link # or pulse
```

With a response requested, it returns `status`: `sent`, `busy`, `unreachable`
(no adapter or proxy can connect, nothing was sent) or `failed` (the frame may
have been woken), with the reason in `error`.

## Part of ESP32 PhotoFrame

| Project | What it is |
| --- | --- |
| [**ESP32 PhotoFrame**](https://github.com/aitjcize/esp32-photoframe) | The firmware for your frame. **Start here**, and if you like the project, [give it a star](https://github.com/aitjcize/esp32-photoframe) |
| [**PhotoFrame server**](https://github.com/aitjcize/esp32-photoframe-server) | Brings in photos from Google Photos, Immich, Synology and more. Runs as a Home Assistant add-on |
| [**ESP Frame**](https://github.com/aitjcize/esp32-photoframe-app) | The app for iPhone and Android |

## License

MIT. See [LICENSE](LICENSE).
