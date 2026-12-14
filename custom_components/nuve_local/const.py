"""Constants for the Nuve Local integration."""

from __future__ import annotations

DOMAIN = "nuve_local"
PLATFORMS = [
    "binary_sensor",
    "button",
    "climate",
    "light",
    "number",
    "select",
    "sensor",
    "switch",
    "time",
]

BACKLIGHT_KEYS = frozenset({"on", "hue", "value", "shadeIndex"})
DISPLAY_SETTINGS_KEYS = frozenset(
    {
        "brightness",
        "brightness_mode",
        "timeFormat",
        "tofEnabled",
        "ledBlinkingEnabled",
        "nightModeEnabled",
        "nightModeStart",
        "nightModeEnd",
    }
)

CONF_LISTEN_HOST = "listen_host"
CONF_LISTEN_PORT = "listen_port"
CONF_THERMOSTAT_HTTPS_PORT = "thermostat_https_port"
CONF_API_HOSTNAME = "api_hostname"
CONF_THERMOSTAT_IP = "thermostat_ip"
CONF_TRUSTED_PROXY_IP = "trusted_proxy_ip"
CONF_SERIAL = "serial"
CONF_CERTIFICATE = "certificate"
CONF_PRIVATE_KEY = "private_key"
CONF_TOKEN_SHA256 = "token_sha256"
CONF_DEPLOYMENT_PROFILE = "deployment_profile"
CONF_PAIRING_DEADLINE = "pairing_deadline"
CONF_AUTOMATIC_BASELINE_CAPTURE = "automatic_baseline_capture"
CONF_OUTDOOR_TEMPERATURE_ENTITY = "outdoor_temperature_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_CONTRACTOR_BRAND = "contractor_brand"
CONF_CONTRACTOR_PHONE = "contractor_phone"
CONF_CONTRACTOR_URL = "contractor_url"
CONF_CONTRACTOR_LOGO_PATH = "contractor_logo_path"
CONF_CONTROL_ENABLED = "control_enabled"
CONF_BOOTSTRAP_FIRMWARE_VERSION = "bootstrap_firmware_version"
CONF_BOOTSTRAP_TECHNICIAN_URL = "bootstrap_technician_url"
CONF_BOOTSTRAP_METADATA_CONFIRMED = "bootstrap_metadata_confirmed"
CONF_BOOTSTRAP_NO_UPDATE_CONFIRMED = "bootstrap_no_update_confirmed"
CONF_TEMP_CORRECTION_VERSION = "temp_correction_version"

DEFAULT_LISTEN_PORT = 18443
DEFAULT_API_HOSTNAME = ""
DEFAULT_CONTROL_ENABLED = False
DEFAULT_DEPLOYMENT_PROFILE = "reverse_proxy"
DEFAULT_AUTOMATIC_BASELINE_CAPTURE = True

DEPLOYMENT_PROFILE_REVERSE_PROXY = "reverse_proxy"
DEPLOYMENT_PROFILE_DIRECT_TLS = "direct_tls"
DEPLOYMENT_PROFILES = frozenset({DEPLOYMENT_PROFILE_REVERSE_PROXY, DEPLOYMENT_PROFILE_DIRECT_TLS})

MAX_REQUEST_SIZE = 1024 * 1024
MAX_CONTRACTOR_LOGO_SIZE = 1024 * 1024
TOKEN_PATTERN = r"[0-9a-fA-F]{64}"
EXPECTED_HOSTS = frozenset({"devapi.nuvehvac.com", "devapi11.nuvehvac.com"})
LIVENESS_TIMEOUT_SECONDS = 135
# Healthy firmware polls every 5 s. A contact that changes nothing but last_seen
# while already available is published at most this often; the in-memory value
# (and every freshness check that uses it) stays exact.
LAST_SEEN_NOTIFY_INTERVAL_SECONDS = 60
# POST /api/sync/alerts: firmware 1.5.8 pushes one {"type": ...} item per alert.
# Any bounded printable type is acknowledged so a future alert type cannot start
# the firmware's uncapped 6 s retry loop.
MAX_ALERTS_PER_PUSH = 32
MAX_ALERT_TYPE_LENGTH = 128
# The alert ID is a positive signed 32-bit integer derived from receipt time
# (monotonic in memory), so acknowledging an alert never needs a disk write.
ALERT_ID_EPOCH_OFFSET = 1_700_000_000
MAX_ALERT_ID = 2**31 - 1
EVENT_DEVICE_ALERT = f"{DOMAIN}_device_alert"
EVENT_THERMOSTAT_STARTUP = f"{DOMAIN}_thermostat_startup"
REQUEST_TIMEOUT_SECONDS = 10
# How often direct TLS checks its certificate files for a renewal, and how soon it
# checks again after files that changed could not be loaded (a renewal mid-write).
CERTIFICATE_RELOAD_INTERVAL_SECONDS = 3600
CERTIFICATE_RELOAD_RETRY_SECONDS = 60
MAX_CONCURRENT_REQUESTS = 4
# Distinct unsupported paths counted individually in diagnostics; later ones share
# one overflow bucket so a misbehaving client cannot grow the counter without bound.
MAX_UNKNOWN_ENDPOINT_KEYS = 32
UNKNOWN_ENDPOINT_OVERFLOW_PATH = "/<other unsupported>"
COMMAND_TIMEOUT_SECONDS = 75
# Every authenticated firmware 1.5.8 DevApi request, including the Settings and
# Auto polls that carry a command body, is abandoned by the thermostat after 20 s.
DEVICE_HTTP_TIMEOUT_SECONDS = 20
# In online mode the 1.5.x firmware emits sparse changes every ten seconds but
# only forces an unchanged full snapshot once per hour. Keep a ten-minute
# delivery margin around that firmware cadence. Command confirmation has its own
# COMMAND_TIMEOUT_SECONDS limit and still requires a post-delivery sample.
MONITOR_MAX_AGE_SECONDS = 70 * 60
MONITOR_FUTURE_SKEW_SECONDS = 30
# Operational fail-closed policy: weather older than fifteen minutes is not
# described as fresh to compressor/AUX lockout logic. A source is fresh while Home
# Assistant has recorded a report from it (its last_reported time) inside this
# window; a sensor that writes only when its value changes can look stale while it
# is working. The weather entity covers a quiet override sensor when it is fresh.
OUTDOOR_MAX_AGE_SECONDS = 900
# How often the configured sources are re-checked, so a source that goes quiet is
# noticed (and the other source used) without waiting for a state event.
OUTDOOR_RECHECK_SECONDS = 60
FORECAST_REFRESH_MINUTES = 45
# One budget for every forecast request of a refresh, including the twice-daily
# fallback, so a stalled provider cannot delay setup longer than one request did.
FORECAST_REQUEST_TIMEOUT_SECONDS = 10
# A transient refresh failure keeps serving the last good forecast for this long.
# Under a day, so at most one served row (today's, after midnight) is past-dated,
# and the firmware discards that one itself.
FORECAST_STALE_GRACE_SECONDS = 6 * 3600
# Refresh outcomes that say nothing about whether a forecast exists.
FORECAST_TRANSIENT_STATUSES = frozenset({"source_timeout", "source_error", "source_unavailable"})
FORECAST_STATUS_PENDING = "pending"
BOOTSTRAP_WINDOW_SECONDS = 120
PAIRING_WINDOW_SECONDS = 5 * 60
TEMP_CORRECTION_VERSIONS_BY_FIRMWARE = {
    "1.5.7.4": frozenset({1, 2}),
    "1.5.8": frozenset({1, 2}),
    "1.6.1.1": frozenset({1, 2, 3}),
}
BOOTSTRAP_FIRMWARE_ALLOWLIST = frozenset(TEMP_CORRECTION_VERSIONS_BY_FIRMWARE)
MIN_TARGET_TEMPERATURE = 18.0
MAX_TARGET_TEMPERATURE = 30.0
MIN_AUTO_TEMPERATURE = 4.0
MAX_AUTO_TEMPERATURE = 32.0
# Plausible outdoor observation range (Celsius) shared by every weather source.
MIN_OUTDOOR_TEMPERATURE = -90.0
MAX_OUTDOOR_TEMPERATURE = 65.0
# Device-originated values can be Fahrenheit setpoints converted to repeating
# Celsius decimals. The exact reference firmware emits a 39 F disabled-vacation
# minimum as 3.888... C, while 90 F is about 32.22 C. Preserve those exact values
# rather than applying the narrower HA command grid at the ingestion boundary.
# Monitor telemetry carries the same value as protobuf float32, which rounds
# 3.8888... down to 3.88888883590698; a JSON echo of that float32 can print as
# 3.8888888. Allow exactly that representation error, and nothing materially
# below the firmware floor.
DEVICE_TEMPERATURE_REPRESENTATION_TOLERANCE = 1e-6
MIN_DEVICE_TEMPERATURE = (39.0 - 32.0) * 5.0 / 9.0 - DEVICE_TEMPERATURE_REPRESENTATION_TOLERANCE
MAX_DEVICE_TEMPERATURE = 33.0
# The exact Home QV4 handlers increment/decrement the active setpoint slider by
# one display unit of the thermostat's own settings.temperatureUnit. HA-originated
# canonical-Celsius commands follow that device grid: whole Celsius when the
# device shows Celsius (0, the live-proven grid), and the exact Celsius conversion
# of whole Fahrenheit when it shows Fahrenheit (1, e.g. 74 F as 23.333... C).
# Home Assistant's own display unit only changes presentation: a value submitted
# in the other unit snaps to the device's nearest in-range stop. Device-originated
# values remain unquantized.
TARGET_TEMPERATURE_STEP = 1.0
FAN_MODE_IDS = frozenset({0, 1, 2})
MIN_FAN_WORKING_PER_HOUR = 10
MAX_FAN_WORKING_PER_HOUR = 60
