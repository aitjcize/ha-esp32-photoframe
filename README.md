# ESP32 PhotoFrame Home Assistant Integration

Home Assistant companion integration for the [ESP32 PhotoFrame](https://github.com/aitjcize/esp32-photoframe) firmware.

This custom integration provides comprehensive control and monitoring for e-ink photoframes running the ESP32 PhotoFrame firmware. It is panel-agnostic — it works with both **6-color (Spectra)** and **16-level grayscale (GC16)** boards (Waveshare PhotoPainter, Seeed Studio XIAO EE02/EE04, and reTerminal E1002/E1003/E1004), since image conversion is handled on-device.

## Features

- **Device Configuration**: Control auto-rotate, rotation mode, deep sleep, and image URL settings
- **Battery Monitoring**: Track battery level and voltage when device is always-on (USB powered or deep sleep disabled)
- **Image Serving**: Serve images from Home Assistant camera/image entities to the photoframe
- **Services**: Control photoframe settings and display images via Home Assistant automations

## Installation

### HACS (Recommended)

1. Add this repository as a custom repository in HACS
2. Search for "ESP32 PhotoFrame" in HACS integrations
3. Click Install
4. Restart Home Assistant

### Manual Installation

1. Copy the `custom_components/esp32_photoframe` folder to your Home Assistant `custom_components` directory
2. Restart Home Assistant

## Configuration

1. Go to **Settings** → **Devices & Services**
2. Click **Add Integration**
3. Search for "ESP32 PhotoFrame"
4. Enter your PhotoFrame hostname (default: `photoframe.local`)
   - 💡 **Tip**: If battery-powered and device appears offline, press the BOOT button to wake it up
5. If you enabled password protection on the frame's own web interface, enter it as the **Frame password** (optional; blank, the default, means none; needs firmware newer than v2.18.0)

The integration will automatically detect your Home Assistant URL and configure the photoframe.

To set, change or clear the frame password later, open the integration under **Settings** → **Devices & Services** and click **Configure**. The change applies straight away, without a reload.

### Device Controls

All settings are available as device controls - no need to dig into configuration options!

- **Use HA Images** switch - Enable to serve images from Home Assistant
- **Media Source** select - Choose which camera/image entity to display
- **Rotation Mode** select - Switch between storage or URL rotation
- **Auto Rotate** switch - Enable/disable automatic rotation
- **Auto Rotate Enabled Sensor** select - Only rotate while a chosen binary sensor is on
- **Deep Sleep** switch - Enable/disable deep sleep for battery saving
- **Rotation Schedule** text - Set when images rotate, using cron rules
- **Time Zone** text - The zone the schedule runs in, as an IANA name or POSIX TZ rule (follows DST)

### Firmware updates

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

## Usage

### Entities
The integration creates the following entities for easy control:

#### Switches
- `switch.esp32_photoframe_auto_rotate` - Toggle automatic image rotation
- `switch.esp32_photoframe_deep_sleep` - Enable/disable deep sleep mode
- `switch.esp32_photoframe_use_ha_images` - Enable/disable Home Assistant image serving

#### Selects
- `select.esp32_photoframe_rotation_mode` - Choose between "storage" or "url" rotation
- `select.esp32_photoframe_media_source` - Select which camera/image entity to serve
- `select.esp32_photoframe_auto_rotate_enabled_sensor` - Gate rotation on a `binary_sensor`: the frame only rotates while it is `on` ("None" = always). For complex conditions, point it at a Template binary-sensor helper.

#### Text Inputs
- `text.esp32_photoframe_rotation_schedule` - Set the rotation schedule as cron rules (`minute hour day-of-week`; separate multiple rules with `;`, e.g. `0 9 1-5; 0 18 0,6`)
- `text.esp32_photoframe_image_url` - Set the image URL for URL rotation mode
- `text.esp32_photoframe_home_assistant_url` - Configure Home Assistant URL
- `text.esp32_photoframe_time_zone` - Set the time zone the rotation schedule runs in, as an IANA name (`Europe/Berlin`) or a POSIX TZ rule (`EST5EDT,M3.2.0,M11.1.0`); the `posix_rule` attribute shows what the device stores

#### Buttons
- `button.esp32_photoframe_rotate_image` - Manually trigger image rotation (like pressing KEY button)
- `button.esp32_photoframe_wake_via_bluetooth` - Wake a supported frame from deep sleep
- `button.esp32_photoframe_use_home_assistant_time_zone` - Set the frame's time zone to Home Assistant's own

#### Sensors
- `sensor.esp32_photoframe_battery_level` - Battery percentage (shows last known value)
- `sensor.esp32_photoframe_battery_voltage` - Battery voltage in volts (shows last known value)

### Wake via Bluetooth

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

### Services

#### `esp32_photoframe.rotate`

Manually trigger image rotation (same as pressing the KEY button):

```yaml
service: esp32_photoframe.rotate
```

#### `esp32_photoframe.display_image`

Display an image from a camera or image entity:

```yaml
service: esp32_photoframe.display_image
data:
  entity_id: camera.front_door
```

#### `esp32_photoframe.wake`

Wake a frame through a Bluetooth adapter or proxy, by the address of its radio
or wake module. The [photo frame server](https://github.com/aitjcize/esp32-photoframe-server)
uses this to wake frames before it sends them a photo. In automations, press
the frame's **Wake via Bluetooth** button instead.

```yaml
service: esp32_photoframe.wake
data:
  mac: "AA:BB:CC:DD:EE:01"
  mode: link # or pulse
```

With a response requested, it returns `status`: `sent`, `busy`, `unreachable`
(no adapter or proxy can connect, nothing was sent) or `failed` (the frame may
have been woken), with the reason in `error`.

### Image Serving for URL Rotation

With **Use HA images** on, the photoframe fetches its pictures from Home Assistant at a URL of its own:

```
http://YOUR_HA_URL:8123/api/esp32_photoframe/image/<token>
```

The frame cannot log in to Home Assistant, so the random token in this URL is what keeps your pictures private. The integration creates it and sends the URL to the frame; there is nothing to configure. The endpoint serves nothing without a valid token, or while that frame's **Use HA images** is off.

By default the endpoint also answers only requests from your local network. If your frame reaches Home Assistant through a public address or Home Assistant Cloud, turn off **Serve images to the local network only** in the integration options.

**Setup for URL Rotation:**

1. Select a camera or image entity with the **Media source** select
2. Set the photoframe to URL rotation mode
3. Turn on **Use HA images**: the photoframe's image URL is set to its Home Assistant URL
4. Images from the selected entity are served to the photoframe; turning **Use HA images** off restores the frame's previous image URL

## How It Works

### URL-Based Rotation with Home Assistant

1. **Setup**: During integration setup, the HA URL is sent to the photoframe via its `/api/config` endpoint
2. **Image Serving**: The integration registers an HTTP endpoint at `/api/esp32_photoframe/image/<token>`, one token per frame
3. **Photoframe Fetches**: When in URL rotation mode, the photoframe fetches images from this endpoint
4. **Dynamic Content**: The endpoint serves images from the configured camera/image entity
5. **Battery Reporting**: When the photoframe wakes up and has the HA URL configured, it posts battery data back to HA

### Deep Sleep vs Always-On

- **Deep Sleep Enabled**: Battery sensors are unavailable. Photoframe wakes periodically to rotate images.
- **Deep Sleep Disabled**: Battery sensors update every 60 seconds. Photoframe stays connected to WiFi.


## License

MIT License - See main photoframe repository for details
