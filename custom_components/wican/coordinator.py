"""DataUpdateCoordinator for WiCAN integration."""

from __future__ import annotations

from datetime import timedelta
import logging
from math import isfinite
import re
from typing import TYPE_CHECKING, Any

from homeassistant.const import MAX_LENGTH_STATE_STATE, Platform
from homeassistant.core import CALLBACK_TYPE, HassJob, HassJobType, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import async_get as async_get_restore_state
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_KEEP_LAST_VALUES,
    CONF_POST_INTERVAL,
    DEFAULT_KEEP_LAST_VALUES,
    DEFAULT_POST_INTERVAL,
    DEVICE_STALE_FACTOR,
    DOMAIN,
    HISTORY_GAPS_MAX,
    LAST_SEEN_KEY,
    MAX_COORDINATOR_KEYS,
    MIN_DEVICE_STALE_SECONDS,
    WICAN_DATA_UPDATE_INTERVAL,
)
from .sleep import DeviceSleep, says_short_wake, updated_sleep

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.restore_state import StoredState

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)

# Matches firmware uptime strings like "01:23:45" or "2d 03:04:05".
_UPTIME_RE = re.compile(r"^(?:(\d+)d\s+)?(\d+):(\d{2}):(\d{2})$")


def _parse_uptime_seconds(raw_value: str) -> int | None:
    """Parse a firmware uptime string or numeric seconds string into seconds."""
    stripped = raw_value.strip()
    match = _UPTIME_RE.match(stripped)
    if match is not None:
        days = int(match.group(1)) if match.group(1) is not None else 0
        return (
            days * 86400
            + int(match.group(2)) * 3600
            + int(match.group(3)) * 60
            + int(match.group(4))
        )
    if stripped.isdigit():
        return int(stripped)
    return None

# WiCAN is push-based via webhooks, so we don't need frequent polling
# This is just for fallback/health check
UPDATE_INTERVAL = timedelta(seconds=WICAN_DATA_UPDATE_INTERVAL)


def _stored_state(hass: HomeAssistant, entity_id: str) -> StoredState | None:
    """Return the state Home Assistant kept for an entity across its restart.

    Home Assistant 2026.11 keys the stored states by entity registry id
    and reads them through ``async_get_stored_state``; before that they
    sat in ``last_states``, by entity id. Reading the old attribute on a
    new Home Assistant raised, which failed the first refresh and left a
    device that had gone quiet looking connected after a restart.
    """
    data = async_get_restore_state(hass)
    read = getattr(data, "async_get_stored_state", None)
    if read is not None:
        stored: StoredState | None = read(entity_id)
        return stored
    return data.last_states.get(entity_id)


class MeatPiDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching WiCAN data."""

    config_entry: MeatPiConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: MeatPiConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.config_entry = config_entry
        self._data: dict[str, Any] = {}
        self._last_push: datetime | None = None
        # The silences that ended since the catch-up last asked: (the last
        # push before, the push that ended it), epoch seconds. The time
        # between the two has no states of this device's sensors; the
        # catch-up writes the logged values of that time (history.py).
        self._data_gaps: list[tuple[float, float]] = []
        self._key_cap_warned = False
        self._keep_last_values = self._keep_last_values_option()
        # What the device last said about sleep (firmware 6.0.0-beta.17).
        self._sleep = DeviceSleep()
        # A silence ended with a push of a short wake (firmware
        # 6.0.0-beta.18): its catch-up waits for a normal wake.
        self._catch_up_waits = False
        self._staleness_unsub: CALLBACK_TYPE | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            config_entry=config_entry,
        )

    @property
    def last_push(self) -> datetime | None:
        """When the device last pushed data (None before the first push)."""
        return self._last_push

    @property
    def sleep(self) -> DeviceSleep:
        """What the device last said about sleep in its pushes."""
        return self._sleep

    def take_data_gaps(self) -> list[tuple[float, float]]:
        """Hand over the silences that ended since the last call."""
        gaps, self._data_gaps = self._data_gaps, []
        return gaps

    @property
    def device_online(self) -> bool | None:
        """Whether the device is pushing data.

        None until the device has been heard from at all (a fresh install
        waiting for its first push), then True while pushes keep arriving
        and False once the staleness health-check has failed.
        """
        if self._last_push is None:
            return None
        return self.last_update_success

    @property
    def keep_last_values(self) -> bool:
        """Whether reading entities keep their last value while the device is away."""
        return self._keep_last_values

    def _keep_last_values_option(self) -> bool:
        """Read the keep-last-values option from the config entry."""
        return bool(
            self.config_entry.options.get(
                CONF_KEEP_LAST_VALUES, DEFAULT_KEEP_LAST_VALUES,
            ),
        )

    @callback
    def _cancel_staleness_timer(self) -> None:
        """Cancel any scheduled one-shot staleness health check."""
        if self._staleness_unsub is not None:
            self._staleness_unsub()
            self._staleness_unsub = None

    @callback
    def _async_staleness_timeout(self, _now: datetime) -> None:
        """Run the staleness check when the threshold window expires."""
        self._staleness_unsub = None
        self.hass.async_create_task(self.async_refresh())

    @callback
    def _schedule_staleness_check(self) -> None:
        """Schedule a one-shot refresh right after the staleness threshold.

        DataUpdateCoordinator.async_set_updated_data() resets the periodic
        refresh to UPDATE_INTERVAL (300 s), which delays offline detection
        well past staleness_threshold() (e.g. 120 s at post_interval=15 s).
        """
        self._cancel_staleness_timer()
        if (
            self._shutdown_requested
            or self._last_push is None
            or not self.last_update_success
        ):
            return
        remaining = (
            self.staleness_threshold()
            - (dt_util.utcnow() - self._last_push).total_seconds()
        )
        delay = max(remaining + 0.5, 0.5)
        job = HassJob(
            self._async_staleness_timeout,
            f"{self.name} staleness check",
            job_type=HassJobType.Callback,
            cancel_on_shutdown=True,
        )
        self._staleness_unsub = async_call_later(self.hass, delay, job)

    async def async_shutdown(self) -> None:
        """Cancel pending staleness timer alongside base coordinator shutdown."""
        self._cancel_staleness_timer()
        await super().async_shutdown()

    @callback
    def async_options_updated(self) -> None:
        """Apply changed options (keep-last-values and staleness threshold)."""
        self._schedule_staleness_check()
        keep_last_values = self._keep_last_values_option()
        if keep_last_values == self._keep_last_values:
            return
        self._keep_last_values = keep_last_values
        self.async_update_listeners()

    @callback
    def async_restore_last_push(self) -> None:
        """Pick up the last push time from before a restart or reload.

        Home Assistant keeps the Last seen sensor's state across restarts.
        Reading it before the first health-check, and before any entity is
        added, lets a device that went quiet before or during the downtime
        start out stale. Without it the device would look connected, and
        its restored readings current, until its next push.
        """
        if self._last_push is not None:
            return
        entity_id = er.async_get(self.hass).async_get_entity_id(
            Platform.SENSOR,
            DOMAIN,
            f"{self.config_entry.entry_id}_{LAST_SEEN_KEY}",
        )
        if entity_id is None:
            return
        stored = _stored_state(self.hass, entity_id)
        if stored is None:
            return
        try:
            restored = dt_util.parse_datetime(stored.state.state)
        except ValueError:
            # Shaped like a timestamp but not a real date: nothing to adopt.
            return
        if restored is None:
            return
        self._last_push = dt_util.as_utc(restored)

    async def _async_update_data(self) -> dict[str, Any]:
        """Health-check the push-based device.

        This is a push-based integration, so we don't actively poll. This
        periodic callback exists to detect when the device has stopped pushing:
        if no webhook data has arrived within the staleness window, raise
        UpdateFailed so entities become unavailable (reading entities hold
        their last value instead when the keep-last-values option is on).
        The transition to unavailable and the recovery are logged once each,
        at info level (log-when-unavailable): a device that stops pushing is
        usually a parked car whose adapter went to sleep, not an error.
        """
        if self._last_push is None:
            # No push received yet; stay available while waiting for the device.
            return self._data

        if self._sleep.asleep:
            # The device said itself that it went to sleep (its last push):
            # away until it pushes again, however short the time since. It
            # was logged when that push came.
            raise UpdateFailed("The device said that it went to sleep")

        threshold = self.staleness_threshold()
        elapsed = (dt_util.utcnow() - self._last_push).total_seconds()
        if elapsed > threshold:
            if self.last_update_success:
                _LOGGER.info(
                    "%s has not pushed for %.0fs (threshold %ss); it is "
                    "asleep or away",
                    self.config_entry.title,
                    elapsed,
                    threshold,
                )
            raise UpdateFailed(
                f"No data received from the device in {elapsed:.0f}s "
                f"(threshold {threshold}s)",
            )

        return self._data

    async def _async_refresh(
        self,
        log_failures: bool = True,  # noqa: ARG002
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Refresh without the base class's error line for a quiet device.

        The only failure of this health-check is a device that stopped
        pushing, which _async_update_data logs at info level itself. An
        unexpected exception is still logged by the base class whatever
        ``log_failures`` says.

        This method is private to Home Assistant's coordinator, which calls
        it with keywords. Only ``log_failures`` is replaced; the rest is
        passed on as given, so a parameter a later release adds does not
        fail every refresh.
        """
        await super()._async_refresh(False, *args, **kwargs)

    def staleness_threshold(self) -> float:
        """Return the seconds without a push after which the device is stale."""
        post_interval = self.config_entry.options.get(
            CONF_POST_INTERVAL, DEFAULT_POST_INTERVAL,
        )
        return float(
            max(post_interval * DEVICE_STALE_FACTOR, MIN_DEVICE_STALE_SECONDS),
        )

    @callback
    def async_update_listeners(self) -> None:
        """Update all registered listeners, isolating failures.

        The base implementation stops at the first listener that raises, so a
        single entity failing to write its state (for example because the
        device pushed a value Home Assistant's state machine rejects) would
        silently abort updates for every entity registered after it. Contain
        each listener so one bad value can never take down the rest.
        """
        for update_callback, _ in list(self._listeners.values()):
            try:
                update_callback()
            except Exception:
                _LOGGER.exception(
                    "Error while updating a WiCAN entity listener; "
                    "continuing with remaining entities",
                )

    async def async_config_entry_first_refresh(self) -> None:
        """Perform first refresh of the coordinator.

        For WiCAN, this is a push-based integration, so we don't poll for data.
        This method initializes the coordinator with empty data and succeeds immediately.
        Entities will be created and will update when the first webhook push arrives.
        """
        _LOGGER.debug(
            "First refresh for WiCAN coordinator (push-based, no polling required)",
        )
        # A device heard from before the restart may have gone quiet since:
        # know that before the health-check below runs.
        self.async_restore_last_push()
        # Initialize with empty data - webhook pushes will populate it
        await self.async_refresh()
        self._schedule_staleness_check()

    def handle_webhook_data(self, data: dict[str, Any]) -> bool:
        """Handle incoming webhook data.

        This is called by the webhook handler when new data arrives.
        It updates the coordinator's data and notifies all listeners.

        Returns True when this push is the one to start the SD-card history
        backfill at: it ended a data gap (the device had been silent past
        the staleness threshold), or a push of a short wake did and the
        backfill waited for this one (_catch_up_due).
        """
        # Defensive: ignore malformed (non-object) payloads instead of raising,
        # so a misbehaving device cannot break state updates for others.
        if not isinstance(data, dict):
            _LOGGER.warning(
                "Ignoring non-object device webhook data (%s)", type(data).__name__,
            )
            return False

        # Validate device identity before processing data
        self._validate_device_identity(data)

        # Detect a resumed-after-gap push BEFORE stamping the new push time.
        resumed_after_gap = False
        if self._last_push is not None:
            now = dt_util.utcnow()
            elapsed = (now - self._last_push).total_seconds()
            resumed_after_gap = elapsed > self.staleness_threshold()
            if resumed_after_gap:
                self._data_gaps.append(
                    (self._last_push.timestamp(), now.timestamp()),
                )
                del self._data_gaps[:-HISTORY_GAPS_MAX]

        # Update internal data store, bounded: known keys always refresh,
        # but a buggy firmware emitting ever-new top-level keys cannot grow
        # the dict without bound (dynamic PID *sensors* are already capped;
        # this bounds the raw data they are fed from).
        for key, value in data.items():
            if key in self._data or len(self._data) < MAX_COORDINATOR_KEYS:
                self._data[key] = value
            elif not self._key_cap_warned:
                self._key_cap_warned = True
                _LOGGER.warning(
                    "Ignoring new payload key %r: more than %d distinct "
                    "top-level keys received from this device",
                    key,
                    MAX_COORDINATOR_KEYS,
                )

        # What the push says about sleep, before anything is notified: the
        # entities read it.
        was_asleep = self._sleep.asleep
        self._sleep = updated_sleep(self._sleep, data.get("status"), dt_util.utcnow())

        # Record the push time so the health-check can detect a stale device.
        self._last_push = dt_util.utcnow()
        if not self.last_update_success and not self._sleep.asleep:
            _LOGGER.info("%s is pushing again", self.config_entry.title)

        # Notify all entities that data has been updated (also marks the
        # coordinator successful again, recovering from any stale state).
        # Contained: a failure while notifying entities must not abort the
        # webhook handler, which still has device-info persistence and
        # PID-discovery work to do after this call.
        try:
            self.async_set_updated_data(self._data)
        except Exception:
            _LOGGER.exception(
                "Unexpected error while notifying entities of new WiCAN data",
            )

        if self._sleep.asleep:
            self._async_note_asleep(first=not was_asleep)

        # After the note above: a device that said it goes to sleep is away
        # from this push on. It has no time left to run out, and the timer
        # of its push before is stopped.
        self._schedule_staleness_check()

        return self._catch_up_due(resumed_after_gap, data.get("status"))

    def _catch_up_due(self, gap_ended: bool, status: Any) -> bool:
        """Whether the catch-up of a gap starts at this push.

        At the push that ended the gap, unless that push says the device is
        in a short wake (firmware 6.0.0-beta.18): it is up for seconds, to
        send something, and a pull of its log would be cut in the middle.
        The catch-up then waits for the first push that does not say so,
        the first one of a normal wake, however soon after the short wake
        that one comes. The gap itself is kept until the log is read
        (take_data_gaps).
        """
        if says_short_wake(status):
            self._catch_up_waits = self._catch_up_waits or gap_ended
            return False
        waited, self._catch_up_waits = self._catch_up_waits, False
        return gap_ended or waited

    def hold_catch_up(self) -> bool:
        """Hold a catch-up that is asked for while the device is in a short wake.

        A push of a short wake asks for none (_catch_up_due), but a probe
        that such a push set off (a new address, a new firmware version)
        and that reached the device does. True: it is held, and the first
        push of a normal wake starts it.
        """
        if not self._sleep.short_wake:
            return False
        self._catch_up_waits = True
        return True

    @callback
    def _async_note_asleep(self, *, first: bool) -> None:
        """The device said in this push that it goes to sleep.

        It is away from this push on, not after the minutes of silence the
        health-check waits for, and the entities follow at once. Said once,
        at info level: a device that goes to sleep does what it should.
        """
        if first:
            wakes_at = self._sleep.wakes_at
            _LOGGER.info(
                "%s went to sleep (%s); it wakes %s",
                self.config_entry.title,
                self._sleep.cause,
                f"at {wakes_at.isoformat(timespec='seconds')} or by its battery voltage"
                if wakes_at is not None
                else "by its battery voltage",
            )
        self.last_update_success = False
        self.last_exception = UpdateFailed("The device said that it went to sleep")
        # (this class's async_update_listeners contains a failing listener)
        self.async_update_listeners()

    def _validate_device_identity(self, data: dict[str, Any]) -> None:
        """Ensure device identity hasn't changed.

        Validates that the device_id in the webhook data matches the stored
        device_id from initial configuration. This prevents a different device
        from impersonating the configured device.

        Raises:
            ConfigEntryError: If device_id mismatch is detected.
        """
        # Extract device_id from webhook data (can be in status dict or top-level)
        status = data.get("status", {})
        if not isinstance(status, dict):
            status = {}
        incoming_device_id = status.get("device_id") or data.get("device_id")

        if not incoming_device_id:
            # No device_id provided - skip validation
            # This maintains backward compatibility with older firmware
            return

        # Compare ids as strings so a firmware that serializes the id as a
        # JSON number still matches the stored string form. A non-scalar id
        # can never match anything and falls through to the mismatch path.
        if isinstance(incoming_device_id, (int, float)) and not isinstance(
            incoming_device_id, bool,
        ):
            incoming_device_id = str(incoming_device_id)

        # Get stored device_id from config entry
        stored_device_id = self.config_entry.data.get("device_id")
        if isinstance(stored_device_id, (int, float)) and not isinstance(
            stored_device_id, bool,
        ):
            stored_device_id = str(stored_device_id)

        if not stored_device_id:
            # First time seeing device_id - this is okay
            # The webhook handler will store it in the config entry
            _LOGGER.debug(
                "No stored device_id yet, accepting incoming device_id: %s",
                incoming_device_id,
            )
            return

        # Validate device_id matches
        if incoming_device_id != stored_device_id:
            _LOGGER.error(
                "Device ID mismatch detected! Expected %s, got %s",
                stored_device_id,
                incoming_device_id,
            )
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="device_mismatch",
                translation_placeholders={
                    "expected": str(stored_device_id),
                    "actual": str(incoming_device_id),
                },
            )

        _LOGGER.debug("Device identity validated: %s", incoming_device_id)

    def normalize_sensor_value(self, key: str, raw_value: Any) -> Any:
        """Normalize raw sensor values.

        Converts string values with unit suffixes to proper numeric types.
        This centralizes value normalization logic for consistency.

        Args:
            key: Sensor key (e.g., "batt_voltage")
            raw_value: Raw value from device

        Returns:
            Normalized value suitable for Home Assistant
        """
        if raw_value is None:
            return None

        # A sensor state must be a scalar. Reject nested structures defensively
        # so a malformed device cannot push a dict/list into an entity state
        # (which Home Assistant would reject at state-write time).
        if isinstance(raw_value, (dict, list)):
            _LOGGER.debug("Ignoring non-scalar value for %s: %r", key, raw_value)
            return None

        # JSON parsing accepts NaN/Infinity/1e999; the state machine does not.
        if isinstance(raw_value, float) and not isfinite(raw_value):
            _LOGGER.debug("Ignoring non-finite value for %s: %r", key, raw_value)
            return None

        if isinstance(raw_value, str):
            return self._normalize_string_value(key, raw_value)

        return raw_value

    def _normalize_string_value(self, key: str, raw_value: str) -> Any:
        """Normalize a string sensor value (unit suffixes, numerics, length)."""
        # Battery voltage: strip "V" / " V" suffix (any case) and convert to float
        # Handles firmware variants: "12.5V", "12.5 V", "12.5v", " 12.5 V "
        if key == "batt_voltage":
            _LOGGER.debug("Raw batt_voltage from device: %r", raw_value)
            stripped = raw_value.strip()
            if stripped.upper().endswith("V"):
                numeric_part = stripped[:-1].strip()
                try:
                    return float(numeric_part)
                except ValueError:
                    _LOGGER.warning(
                        "Failed to parse battery voltage: %r (numeric part: %r)",
                        raw_value, numeric_part,
                    )
                    return raw_value

        if key == "uptime":
            return _parse_uptime_seconds(raw_value)

        # Generic numeric string conversion
        cleaned = raw_value.replace(".", "", 1).replace("-", "", 1)
        if cleaned.isdigit():
            try:
                return float(raw_value) if "." in raw_value else int(raw_value)
            except ValueError:
                pass

        # The state machine rejects states longer than 255 characters.
        # Truncate instead of letting the write blow up.
        if len(raw_value) > MAX_LENGTH_STATE_STATE:
            _LOGGER.warning(
                "Truncating overlong value for %s (%d characters)",
                key,
                len(raw_value),
            )
            return raw_value[:MAX_LENGTH_STATE_STATE]

        return raw_value

    def get_sensor_value(self, sensor_key: str) -> Any | None:
        """Get value for a specific sensor."""
        return self._data.get(sensor_key)
