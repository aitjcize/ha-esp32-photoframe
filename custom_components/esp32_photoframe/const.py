"""Constants for the ESP32 PhotoFrame integration."""

DOMAIN = "esp32_photoframe"

# Configuration
CONF_HOST = "host"
CONF_HA_URL = "ha_url"

# Default values
DEFAULT_SCAN_INTERVAL = 60  # seconds
DEFAULT_PORT = 80

# API endpoints
API_CONFIG = "/api/config"
API_BATTERY = "/api/battery"
API_SENSOR = "/api/sensor"
API_SYSTEM_INFO = "/api/system-info"
API_DISPLAY_IMAGE = "/api/display-image"
API_ROTATE = "/api/rotate"
API_OTA_STATUS = "/api/ota/status"
API_OTA_CHANNEL = "/api/ota/channel"
OTA_CHANNELS = ("stable", "dev")
API_CURRENT_IMAGE = "/api/current_image"
API_PROCESSING_SETTINGS = "/api/settings/processing"

# Services
SERVICE_ROTATE = "rotate"
SERVICE_DISPLAY_IMAGE = "display_image"

# Image serving. Each frame fetches IMAGE_ENDPOINT_PATH/<its image token>; the
# bare path (what older releases configured) serves nothing.
IMAGE_ENDPOINT_PATH = "/api/esp32_photoframe/image"
CONF_IMAGE_TOKEN = "image_token"
# Options: refuse image requests from outside the local network (default on),
# and the frame's own image URL from before "Use HA images" was turned on
CONF_IMAGE_LOCAL_ONLY = "image_local_only"
CONF_PREVIOUS_IMAGE_URL = "previous_image_url"

# The frame's KEY button: firmware that reports a long press posts this state
# to the notify endpoint; the KEY event entity of the entry hears it through
# this dispatcher signal (formatted with the entry id)
NOTIFY_KEY_LONG_PRESS = "key_long_press"
EVENT_LONG_PRESS = "long_press"
SIGNAL_KEY_EVENT = "esp32_photoframe_key_{}"

# The older device-wide keys a frame with rotate_schedules keeps per schedule
SCHEDULE_FIELDS = {"rotation_mode": "source", "image_url": "url", "rotate_cron": "cron"}
