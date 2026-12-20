"""Constants for the MeatPi integration."""

# The Home Assistant domain is a permanent identifier: every existing config
# entry, entity-registry row, and device identifier is keyed by it, so it
# stays "wican" even though the integration is branded MeatPi (see
# notes/MEATPI_INTEGRATION_PLAN.md, decision D1).
DOMAIN = "wican"

MANUFACTURER = "MeatPi"

# Configuration
CONF_DEVICE_TYPE = "device_type"
CONF_HAS_REPORTED_GPS = "has_reported_gps"
CONF_POST_INTERVAL = "post_interval"
DEFAULT_POST_INTERVAL = 15  # seconds
MIN_POST_INTERVAL = 1
MAX_POST_INTERVAL = 3600

# Webhook Registration
WEBHOOK_REGISTRATION_TIMEOUT = 10  # seconds
WEBHOOK_RETRY_DELAY_BASE = 2  # seconds for exponential backoff
WEBHOOK_MAX_RETRIES = 3
# A firmware that does not read push replies whose registration failed is
# registered again when it pushes, at most this often.
REGISTRATION_RETRY_INTERVAL = 300  # seconds

# Settings in the push reply. A firmware that reads the reply to its own
# push reports the revision of the webhook settings it holds in every push
# (status.webhook_rev). When that is not the revision Home Assistant wants
# the device to have, the reply carries the settings: the only way to hand
# them to a car that pushes but cannot be reached (asleep at start, on LTE
# without a VPN).
WEBHOOK_REV_KEY = "webhook_rev"
WEBHOOK_REV_LENGTH = 8  # hex characters of the revision Home Assistant sends
WEBHOOK_REV_MAX_LENGTH = 16  # what the device stores and reports
# Entry data: the device reported a revision in its last push, so it reads
# replies and a registration may carry "rev".
CONF_READS_PUSH_REPLY = "reads_push_reply"
# Entry data: the revision of the webhook settings the device holds, as the
# last registration it accepted or its last push reported it. A device that
# holds the settings a registration would give it loses nothing when the
# registration cannot reach it (asleep when Home Assistant starts).
CONF_HELD_WEBHOOK_REV = "held_webhook_rev"
# Entry data: the entry was made by a release that kept no record of the
# settings the device holds (schema 1.2 and older). Its device holds the
# settings that release gave it, which this one cannot compare with its own:
# until a registration is accepted or a push reports a revision, a device
# that cannot be reached is no more broken than it was before the upgrade.
CONF_HELD_BY_EARLIER_RELEASE = "webhook_settings_from_earlier_release"
# The device decides by itself whether it trusts a reply, and Home Assistant
# cannot see the verdict: the body for one unchanged difference is repeated
# at most this often.
PUSH_REPLY_REPEAT_INTERVAL = 300  # seconds
PUSH_REPLY_MAX_BYTES = 2048  # the device ignores a longer reply body

# Minimum supported firmware per release stream (device contract v2).
# Older firmware keeps telemetry working but gets a persistent repair
# issue telling the user a firmware update is required; legacy device
# accommodations below these versions are no longer maintained.
MIN_FIRMWARE_BY_STREAM = {
    "pro": (6, 0),
    "obd": (5, 0),
    "usb": (5, 0),
}

# IP Caching
IP_CACHE_DURATION = 300  # 5 minutes in seconds

# mDNS Resolution
MDNS_RESOLUTION_TIMEOUT = 5  # seconds

# Device HTTP API (firmware V6+). Telemetry stays webhook-push on every
# firmware; these routes are the control/discovery surface of V6 devices.
API_STATUS_PATH = "/api/status"
API_SETTINGS_PATH = "/api/settings"
API_RESTART_PATH = "/api/restart"
API_RTC_SYNC_PATH = "/api/rtc/sync"
API_PROBE_TIMEOUT = 10  # seconds per probe request
API_REQUEST_TIMEOUT = 35  # seconds; /api/rtc/sync may block up to ~32 s

# The device's admin password (firmware 6.0.0-beta.16, GitHub issue #1106).
# With it on, every request to the device needs the password or an app
# token. Home Assistant never keeps the password: it exchanges it once for
# an app token the device hands out (POST /api/auth/token), keeps that in
# the config entry (CONF_TOKEN) and sends it with every request.
API_AUTH_TOKEN_PATH = "/api/auth/token"  # noqa: S105  (a route, not a secret)
AUTH_TOKEN_NAME_PREFIX = "Home Assistant"  # noqa: S105  (a label, not a secret)
AUTH_TOKEN_MAX_LENGTH = 128  # the longest app token taken from a device
AUTH_FIRMWARE_MIN = "6.0.0-beta.16"  # the first firmware with app tokens
# One request while a device is added: does it ask for a password?
AUTH_PREFLIGHT_TIMEOUT = 5  # seconds

# The device's encrypted connection (firmware 6.0.0-beta.18). The device
# answers on port 443 with a certificate it made itself: no authority signed
# it, so Home Assistant keeps its SHA-256 from the first contact
# (CONF_TLS_FINGERPRINT) and from then on speaks https to the device and
# accepts that certificate only. GET /api/auth/state names the fingerprint
# and needs no password. An entry without the key speaks plain http, as
# every entry did before.
API_AUTH_STATE_PATH = "/api/auth/state"
CONF_TLS_FINGERPRINT = "tls_fingerprint"  # 64 hex digits
DEVICE_HTTPS_PORT = 443
TLS_FINGERPRINT_BYTES = 32  # a SHA-256
TLS_STATE_TIMEOUT = 5  # seconds for one question about the certificate
TLS_STATE_MAX_BYTES = 4096  # the answer is a few hundred bytes
# The flow that asks the user about a device that shows another certificate:
# Home Assistant's reauthentication flow, started with this member in its
# data (helpers of device_tls.py, the config flow's certificate steps).
REAUTH_CERTIFICATE = "certificate_changed"

# Bounds on device API responses. A healthy device is far below these; a
# glitching or hostile one must not be able to balloon memory or the
# capability set.
MAX_API_RESPONSE_BYTES = 262144  # 256 KiB
MAX_API_ERROR_BODY_CHARS = 200  # of a refusal's answer, kept on the error
MAX_API_COMPONENTS = 128
MAX_API_COMPONENT_NAME_LENGTH = 64

# When the capability probe has never succeeded (device asleep/unreachable at
# setup), retry it when telemetry pushes arrive — but at most this often.
PROBE_RETRY_INTERVAL = 300  # seconds

# History backfill (SD-card data logger → HA long-term statistics).
# See notes/HISTORICAL_DATA_SYNC.md for the design.
CONF_HISTORY_SYNC = "history_sync"
DEFAULT_HISTORY_SYNC = True
# Hours the device recorded replace the live statistics of the same hour by
# default (the log is the complete record; the live pushes are samples of
# it, and the drive's last hour would otherwise keep only the minutes after
# the car got home). True = the old rule: an hour Home Assistant already
# has is never touched.
CONF_HISTORY_PREFER_LIVE = "history_prefer_live"
DEFAULT_HISTORY_PREFER_LIVE = False
COMPONENT_DATA_LOGGER = "data_logger"
LOGGER_STATUS_PATH = "/api/logger"
LOGGER_EXPORT_PATH = "/api/logger/export"
FS_LIST_PATH = "/api/fs/list"
FS_DOWNLOAD_PATH = "/api/fs/download"
HISTORY_STORAGE_VERSION = 1
# Bounds: a healthy device is far below these; a glitching one must not be
# able to stall the event loop or balloon memory/statistics.
HISTORY_MAX_AGE_DAYS = 30  # never import rows older than this
HISTORY_FUTURE_SKEW = 300  # seconds of clock skew tolerated into the future
HISTORY_MAX_ROWS_PER_SYNC = 200_000
HISTORY_MAX_FILE_BYTES = 8 * 1024 * 1024
HISTORY_MAX_FILES_PER_SYNC = 48
HISTORY_MAX_PIDS_PER_SYNC = 200
HISTORY_EXPORT_PAGE_ROWS = 2000  # rows requested per export page (the firmware's cap)
HISTORY_EXPORT_MAX_PAGES = 200
HISTORY_EXPORT_PAGE_BYTES = 2 * 1024 * 1024  # size cap per export page
# The firmware stamps its rows in epoch milliseconds (issue #984); a stamp
# past this is read as milliseconds, anything below as seconds.
HISTORY_TS_MS_THRESHOLD = 100_000_000_000
# Follow-up runs: rows of the hour still running are imported this many
# seconds past the top of the next hour (the device's last batch of the
# hour lands up to its flush interval later); a device with more than one
# run could take is read again after this delay, at most this many times
# in a row.
HISTORY_FOLLOWUP_HOUR_MARGIN = 90
HISTORY_FOLLOWUP_MORE_DELAY = 60
HISTORY_MAX_FOLLOWUPS = 20
# An hour is imported only once it has been over for this long. Home
# Assistant writes each sensor's row of an hour itself, ten seconds past
# the top of the next one, without looking whether a row is there: a row
# imported before that makes its write fail, and that write carries the
# hour of EVERY sensor of the installation (recorder/statistics.py,
# _compile_hourly_statistics). The follow-up's margin above is past this.
HISTORY_HOUR_SETTLE = 30
# The record of the catch-up (history_log.py): the last runs with why each
# ran and how it ended, and the triggers that started none, kept across a
# restart of Home Assistant for the diagnostics.
HISTORY_LOG_STORAGE_VERSION = 1
HISTORY_LOG_MAX_RUNS = 40
HISTORY_LOG_MAX_ERRORS = 4  # errors of one run kept in its record
HISTORY_LOG_SAVE_DELAY = 30  # seconds a changed record waits for its write
# Why a run was asked for.
HISTORY_TRIGGER_PUSH = "push_after_silence"
HISTORY_TRIGGER_PROBE = "device_reached"
HISTORY_TRIGGER_BUTTON = "button"
HISTORY_TRIGGER_FOLLOWUP = "followup"
HISTORY_TRIGGER_RATE_LIMIT = "after_rate_limit"
HISTORY_TRIGGER_KEPT = "kept_hours"
# Why a trigger started no run.
HISTORY_NOT_RUN_OPTION_OFF = "option_off"
HISTORY_NOT_RUN_NO_LOGGER = "no_data_logger"
HISTORY_NOT_RUN_AUTH = "device_asks_for_its_password"
HISTORY_NOT_RUN_CERTIFICATE = "certificate_changed"
HISTORY_NOT_RUN_SHORT_WAKE = "short_wake"
HISTORY_NOT_RUN_RATE_LIMIT = "rate_limited"
HISTORY_NOT_RUN_FOLLOWUPS = "followups_used_up"
# How a run ended.
HISTORY_OUTCOME_NOT_REACHED = "device_not_reached"
HISTORY_OUTCOME_ENDED_EARLY = "ended_before_the_newest_file"
HISTORY_OUTCOME_IMPORTED = "imported"
HISTORY_OUTCOME_WAITING = "waiting_for_the_hour_to_end"
HISTORY_OUTCOME_FAILED = "failed"
HISTORY_OUTCOME_NO_ROWS = "no_new_rows"
HISTORY_OUTCOME_NOTHING = "nothing_to_import"

# Values of the device itself in its log (firmware 6.0.0-beta.15): rows
# named ``device.<key>`` with the key of the status push. They fill the
# status sensor of that key, never a PID sensor of the same name.
HISTORY_DEVICE_SOURCE = "device"
HISTORY_DEVICE_SENSOR_KEYS = frozenset({"batt_voltage"})

# The last hour of a drive (2.0.0-beta2). The rows of the hour still
# running are kept (their hourly figures, per sensor) and imported from
# that copy when the hour has ended and the device does not answer: it
# went to sleep a few minutes after it got home. Hours kept longer than
# this are dropped unimported.
HISTORY_KEPT_MAX_AGE = 7 * 86400
# The stored marks say which import wrote them. Marks without it are from
# a version that imported the logged number unconverted: when the entry
# has a sensor Home Assistant keeps in another unit than the device logs,
# the device's log is read again from its start, once, and the hours it
# still holds are imported again in the right unit.
HISTORY_IMPORT_GENERATION = 2

# The History page (history_states.py): what the device logged while Home
# Assistant heard nothing from it, written as states of that time. It
# writes into the recorder's own table, so only on the recorder database
# versions it was tested with (53: Home Assistant 2026.2.3, 2026.10.4 and
# 2026.11.2, the firmware repository's `hadrive` and `habackfill`); the device
# catalog can add a version or block one without an integration release
# (``integration.history_states`` in device_catalog.json).
CONF_HISTORY_STATES = "history_states"
DEFAULT_HISTORY_STATES = True
HISTORY_STATES_RECORDER_SCHEMAS = frozenset({53})
# How dense the away time is drawn: a sensor gets a state when its value
# changed and not sooner than this many seconds after its last one. An
# option of the entry. 0 = every change the device logged, the finest
# there is; measured on the bench Pi (SQLite, 2026-11-22) a state costs
# about 110 bytes of database until the recorder purges it and 0.12 ms
# of the recorder's time. The default of 1 s is every change for a value
# the device reads once a second or less often (every usual poll table),
# and holds a value read several times a second to 3,600 states an hour.
CONF_HISTORY_STATES_STEP = "history_states_step"
DEFAULT_HISTORY_STATES_STEP = 1
MIN_HISTORY_STATES_STEP = 0
MAX_HISTORY_STATES_STEP = 3600
# One run's cap: 50,000 states are one write of about 6 s on that Pi.
# A run over it widens its spacing instead (history_states.py).
HISTORY_STATES_MAX_PER_RUN = 50_000
HISTORY_STATES_WRITE_TIMEOUT = 120  # seconds the recorder gets for one write
HISTORY_GAPS_MAX = 16  # silences remembered until the log was read over them
CATALOG_MAX_RECORDER_SCHEMAS = 64

# The GPS track (2026-11-06): the device serves the recorded fix as a GPX
# document (GET /api/logger/gpx); the save_gpx service writes it under
# <config>/www/wican/ so it can be fetched as /local/wican/<file>.
LOGGER_GPX_PATH = "/api/logger/gpx"
# the device's clock journal (firmware issue #984): every set or step of its
# clock with the log files that were open; rows written before a step carry
# the old clock and are re-based with it (bounded on the device to ~96 KB)
CLOCK_JOURNAL_PATH = "/sd/logs/clock.jsonl"
# the GPS track card (a Lovelace custom card shipped with the integration,
# served from custom_components/wican/www and registered as a frontend
# resource at setup, so no manual resource entry is needed)
FRONTEND_STATIC_URL = "/wican-static"
GPX_CARD_FILE = "wican-gpx-card.js"
DATA_FRONTEND_REGISTERED = "wican_frontend_registered"
CLOCK_JOURNAL_MAX_BYTES = 256 * 1024
CLOCK_JOURNAL_BOOT_SLACK_MS = 5000
GPX_PAGE_BYTES = 4 * 1024 * 1024
GPX_PAGE_POINTS = 4000
GPX_MAX_PAGES = 10
GPX_DIR = "wican"
SERVICE_SAVE_GPX = "save_gpx"
ATTR_HOURS = "hours"
DEFAULT_GPX_HOURS = 24
MAX_GPX_HOURS = 24 * 30

# Sleep requests (firmware 6.0.0-beta.17). Home Assistant keeps a device
# awake, puts it to sleep, puts it to sleep with a wake time, and the device
# says in its pushes what it is about to do (the status keys below) and
# sends one last push when it goes to sleep.
COMPONENT_SLEEP_MANAGER = "sleep_manager"
API_SLEEP_PATH = "/api/sleep"
API_SLEEP_KEEP_AWAKE_PATH = "/api/sleep/keep_awake"
API_SLEEP_NOW_PATH = "/api/sleep/now"
# GET /api/sleep carries this key on a firmware that takes the requests.
SLEEP_REQUESTS_PROBE_KEY = "keep_awake_s"
SLEEP_FIRMWARE_MIN = "6.0.0-beta.17"  # the first firmware with them
# Who asks, as the device logs it and shows it on its own page.
SLEEP_REQUEST_BY = "Home Assistant"
# Keep awake is a lease on the device that ends by itself. Home Assistant
# asks for a short one and renews it while the switch is on, so a Home
# Assistant that goes away cannot keep a car awake for long.
KEEP_AWAKE_LEASE_SECONDS = 900
KEEP_AWAKE_RENEW_SECONDS = 300
# A push shows that the device is reachable: a lease that could not be set
# is tried again then, at most this often.
KEEP_AWAKE_RETRY_SECONDS = 30
KEEP_AWAKE_MAX_HOURS = 24 * 7  # the longest "keep awake for" of the action
# The wake time of a sleep that is asked for, as the device takes it.
WAKE_AFTER_MIN_SECONDS = 10
WAKE_AFTER_MAX_SECONDS = 7 * 24 * 3600
SERVICE_SLEEP = "sleep"
SERVICE_KEEP_AWAKE = "keep_awake"
ATTR_WAKE_AFTER = "wake_after"
ATTR_DURATION = "duration"
ATTR_POLL = "poll"  # keep_awake: the car stays polled meanwhile (on unless said)
# The push's status keys about sleep.
STATUS_SLEEP_STATE = "sleep_state"
STATUS_SLEEP_CAUSE = "sleep_cause"
STATUS_SLEEP_IN_S = "sleep_in_s"
STATUS_KEEP_AWAKE_S = "keep_awake_s"
STATUS_WAKE_AFTER_S = "wake_after_s"
# The battery alerts and the short wake (firmware 6.0.0-beta.18): seven
# more status keys. `short_wake` is in every push, like `sleep_state`; the
# other six ride every full push (the first one of a start, the one after
# a push that was not taken) and then the pushes in which they changed. An
# older firmware sends none.
STATUS_SHORT_WAKE = "short_wake"
STATUS_BATTERY_LOW = "battery_low"
STATUS_BATTERY_LOW_LAST_TIME = "battery_low_last_time"
STATUS_BATTERY_LOW_LAST_V = "battery_low_last_v"
STATUS_BATTERY_PROTECT = "battery_protect"
STATUS_BATTERY_PROTECT_V = "battery_protect_v"
STATUS_BATTERY_PROTECT_TIME = "battery_protect_time"
DEVICE_SLEEP_STATE_SLEEPING = "sleeping"
DEVICE_SLEEP_CAUSE_NONE = "none"
# The Sleep state sensor's values.
SLEEP_STATE_KEY = "sleep_state"
SLEEP_STATE_AWAKE = "awake"
SLEEP_STATE_COUNTDOWN = "countdown"
SLEEP_STATE_ASLEEP = "asleep"
SLEEP_STATES = (SLEEP_STATE_AWAKE, SLEEP_STATE_COUNTDOWN, SLEEP_STATE_ASLEEP)
SLEEP_CAUSES = ("none", "delay", "critical", "request", "guard", "test")
# Two estimates of the same moment taken from two pushes differ by the
# pushes' own jitter: within this many seconds the first one is kept.
SLEEP_TIME_JITTER_SECONDS = 5
# Bounds on what a device may claim (a glitching one must not push a
# timestamp years away into a sensor's attributes).
SLEEP_MAX_SECONDS = 8 * 24 * 3600
KEEP_AWAKE_KEY = "keep_awake"
SLEEP_NOW_KEY = "sleep_now"
# The battery alerts' entities (firmware 6.0.0-beta.18).
BATTERY_LOW_KEY = "battery_low"
BATTERY_LOW_TIME_KEY = "battery_low_time"
BATTERY_PROTECT_KEY = "battery_protect"
BATTERY_PROTECT_TIME_KEY = "battery_protect_time"
# Bounds on the two records of the battery alerts (the last low-battery
# warning, the battery protection's last time), as a device may claim
# them: a reading no car battery gives is none, and neither is a time from
# before any device clock was set (the firmware's own test of a set clock)
# or one more than a day ahead.
BATTERY_RECORD_MAX_VOLTS = 40.0
BATTERY_RECORD_TIME_MIN = 1_700_000_000
BATTERY_RECORD_TIME_AHEAD_SECONDS = 24 * 3600
# Seconds between two catch-up runs of one entry that pushes trigger. It
# was 300 until 2.0.0-beta2: a car home again within five minutes of the
# last run (Home Assistant's start, a short trip, WiFi at the edge of its
# range) was read up to five minutes late, and a device that sleeps five
# minutes after the engine stops was asleep by then.
HISTORY_SYNC_MIN_INTERVAL = 30

# Remote device catalog: declarative device-type definitions pulled from
# GitHub (like params.json), so a new MeatPi product gets first-class
# support without an integration release. Design: notes/device-contract/DEVICE_CATALOG.md.
# Living document: https://github.com/meatpiHQ/meatpi-devices
DEVICE_CATALOG_URL = (
    "https://raw.githubusercontent.com/meatpiHQ/meatpi-devices/main/"
    "device_catalog.json"
)
CATALOG_SCHEMA_VERSION = 1
CATALOG_STORAGE_KEY = f"{DOMAIN}.device_catalog"
CATALOG_STORAGE_VERSION = 1
CATALOG_REFRESH_INTERVAL = 86400  # seconds between remote fetch attempts
CATALOG_FETCH_TIMEOUT = 15  # seconds
CATALOG_MAX_BYTES = 262144  # 256 KiB fetch cap
# Bounds on catalog content — a compromised or corrupt catalog must not be
# able to balloon the registry or entity set.
CATALOG_MAX_DEVICE_TYPES = 64
CATALOG_MAX_KEYWORDS = 8
CATALOG_MAX_KEYWORD_LENGTH = 32
CATALOG_MAX_MODEL_LENGTH = 64
CATALOG_MAX_SENSORS = 32
CATALOG_MAX_FIELD_LENGTH = 128

# PID parameter definitions (params.json). Fetched from the wican-fw
# vehicle-profiles pipeline on every entry setup/reload (the "reload the
# integration to get your new parameter" support flow), coalesced across
# concurrent setups, persisted in .storage; the bundled file is the
# offline fallback.
PARAMS_STORAGE_KEY = f"{DOMAIN}.params"
PARAMS_STORAGE_VERSION = 1
PARAMS_FETCH_DEDUPE_WINDOW = 30  # seconds; folds concurrent setups into one fetch
PARAMS_MAX_BYTES = 1048576  # 1 MiB fetch cap (file is ~55 KiB today)
PARAMS_MAX_ENTRIES = 5000
PARAMS_MAX_KEY_LENGTH = 128
PARAMS_MAX_FIELD_LENGTH = 256

# Webhook pushes may arrive gzip-compressed (LTE data saving). aiohttp
# inflates transparently but only bounds the *compressed* size, so the
# handler reads at most this many decompressed bytes — a compression bomb
# stops inflating at the cap instead of ballooning memory. A healthy
# payload is a few KiB.
MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024

# Trouble codes (firmware 6, the autopid component). The device reads the
# car's trouble codes by itself every `dtc_scan_period_min` and keeps the last
# scan as a report; Home Assistant reads that report and can start a scan.
# The route that clears codes is deliberately not used.
COMPONENT_AUTOPID = "autopid"
API_DTC_PATH = "/api/autopid/dtc"
API_DTC_SCAN_PATH = "/api/autopid/dtc/scan"
# The report is read at a push only, at most this often...
DTC_REFRESH_SECONDS = 300
# ...this soon after a push that ended a silence (the device may have
# scanned while it was away from Home Assistant)...
DTC_CONNECT_DELAY_SECONDS = 30
# ...and this often while a scan runs, at most DTC_SCAN_FOLLOW_MAX times in
# a row (a scan of a car takes seconds to a few minutes).
DTC_SCAN_FOLLOW_SECONDS = 20
DTC_SCAN_FOLLOW_MAX = 15
# Bounds on what a device may claim, and the most codes the sensor lists in
# its attributes (the state counts them all).
DTC_MAX_ITEMS = 256
DTC_MAX_CODES = 50
DTC_CODE_MAX_LENGTH = 24
DTC_KIND_MAX_LENGTH = 24
DTC_ECU_MAX_LENGTH = 24
DTC_DESCRIPTION_MAX_LENGTH = 200
TROUBLE_CODES_KEY = "trouble_codes"
SCAN_TROUBLE_CODES_KEY = "scan_trouble_codes"
# Fired on the event bus for each code that was not in the last report.
EVENT_DTC = f"{DOMAIN}_dtc"

# Cap on distinct top-level payload keys retained by the coordinator: a
# healthy device sends a handful (status, autopid_data, config, gps, ...);
# a buggy firmware emitting rotating keys must not grow memory forever.
MAX_COORDINATOR_KEYS = 32

# Device API levels (capability probe result)
API_LEVEL_LEGACY = 0  # webhook-only firmware (pre-V6)
API_LEVEL_V6 = 6  # full /api/* HTTP surface

# Dispatcher signal fired when a capability probe finishes; suffixed with
# the entry_id so platforms of other entries never react.
SIGNAL_CAPABILITIES_UPDATED = f"{DOMAIN}_capabilities_updated"

# GPS / Location Tracking
GPS_ACCURACY_THRESHOLD = 200  # meters - filter out low accuracy GPS fixes
MIN_GPS_LATITUDE = -90.0
MAX_GPS_LATITUDE = 90.0
MIN_GPS_LONGITUDE = -180.0
MAX_GPS_LONGITUDE = 180.0

# GitHub API
GITHUB_API_RELEASES_URL = "https://api.github.com/repos/{owner}/{repo}/releases"
GITHUB_OWNER = "meatpiHQ"
GITHUB_REPO = "wican-fw"

# Firmware Update
FIRMWARE_DOWNLOAD_TIMEOUT = 120  # 2 minutes to download from GitHub
FIRMWARE_UPLOAD_TIMEOUT = 180  # 3 minutes to upload to device
GITHUB_API_TIMEOUT = 30  # seconds for GitHub API requests
FIRMWARE_UPDATE_REBOOT_DELAY = 2  # seconds to wait before refreshing after update
OTA_V6_ENDPOINT = "/api/ota/upload"  # contract v2: raw octet-stream body
OTA_LEGACY_ENDPOINT = "/upload/ota.bin"  # migration bridge for pre-v5 firmware
OTA_FORM_FIELD = "ota_file"

# Update Coordinator
GITHUB_RELEASES_UPDATE_INTERVAL = 3600  # 1 hour

# WiCAN Data Coordinator (push-based fallback polling)
WICAN_DATA_UPDATE_INTERVAL = 300  # seconds (5 minutes)

# Device availability: mark entities unavailable when the device has not pushed
# data within max(post_interval * DEVICE_STALE_FACTOR, MIN_DEVICE_STALE_SECONDS).
DEVICE_STALE_FACTOR = 5
MIN_DEVICE_STALE_SECONDS = 120

# What the entities that carry a device reading (status and PID sensors, the
# location) show while the device is away. False: they go unavailable with
# the device. True: they keep their last received value, and the Connected
# and Last seen sensors say how current it is. Entities that act on the
# device or describe its live links follow the device either way.
CONF_KEEP_LAST_VALUES = "keep_last_values"
DEFAULT_KEEP_LAST_VALUES = False

# Where the PID parameter definitions (params.json: each sensor's unit,
# class and icon) and the device catalog come from. False: the newest ones
# on GitHub, fetched at each setup and kept in .storage, over the copies this
# release bundles. True: only the copies this release bundles, so a sensor's
# unit or class changes only with an integration update the user installs:
# a unit a newer params.json gives a sensor that had none suppresses its
# long-term statistics until the user fixes them (the recorder's "units
# changed" issue). The definitions are shared by every WiCAN entry, so any
# entry with this on keeps them all on the release's.
CONF_RELEASE_DEFINITIONS = "release_definitions"
DEFAULT_RELEASE_DEFINITIONS = False

# Key of the Last seen sensor. The coordinator reads that sensor's restored
# state at startup, so both sides must agree on its unique id.
LAST_SEEN_KEY = "last_seen"

# Bounds on device-reported data. A healthy device never exceeds these; a
# misbehaving one (corrupted memory, hostile caller) must not be able to grow
# the entity registry or the config entry without limit.
MAX_DYNAMIC_PID_SENSORS = 1000
MAX_PID_KEY_LENGTH = 128
MAX_PID_CONFIG_FIELD_LENGTH = 64

# A PID's value is computed on the device (B3*100/255): three decimals keep
# every reading a car gives and spare the state 13 digits of arithmetic.
PID_VALUE_DECIMALS = 3

# Asking the device of a removed entry to stop posting: every address of
# the device together, and the largest answer read from it.
WEBHOOK_RELEASE_TIMEOUT = 10  # seconds
WEBHOOK_SETTINGS_MAX_BYTES = 16384

# The webhook ids of removed entries, kept answering 410 Gone for a device
# that could not be told (removed_webhooks.py). The newest this many.
REMOVED_WEBHOOKS_STORAGE_KEY = f"{DOMAIN}.removed_webhooks"
REMOVED_WEBHOOKS_STORAGE_VERSION = 1
MAX_REMOVED_WEBHOOKS = 64
MAX_DEVICE_INFO_FIELD_LENGTH = 255
