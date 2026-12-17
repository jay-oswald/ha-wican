"""Sleep requests: keep a device awake, put it to sleep, know when it sleeps.

Firmware 6.0.0-beta.17 takes three requests (``POST`` and ``DELETE
/api/sleep/keep_awake``, ``POST /api/sleep/now``) and says in every push
what it is about to do about sleep, with one last push at the moment it
goes to sleep. This module holds what Home Assistant makes of that:

- :class:`DeviceSleep` and :func:`updated_sleep`: what the device last said,
  kept across pushes (a push in ``changed`` mode carries only what changed);
- :class:`KeepAwake`: the keep-awake lease of one device. On the device a
  lease ends by itself; Home Assistant asks for a short one and renews it
  for as long as it is wanted, so a Home Assistant that goes away cannot
  keep a car awake for long. Wanted is an intent, not a state of the
  device: it is kept while the device is asleep or out of reach, and the
  lease is set again as soon as the device pushes;
- :func:`async_request_sleep`: the one way a sleep is asked for (the
  button, the action), with the device's refusals in the user's words.

Firmware 6.0.0-beta.18 adds the battery alerts to the pushes (the
low-battery warning and the battery protection, each with the record of its
last time) and the short wake: a device that is up for seconds, only to
send something, has not woken up as far as Home Assistant is concerned.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http import HTTPStatus
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_RECORD_MAX_VOLTS,
    BATTERY_RECORD_TIME_AHEAD_SECONDS,
    BATTERY_RECORD_TIME_MIN,
    DEVICE_SLEEP_CAUSE_NONE,
    DEVICE_SLEEP_STATE_SLEEPING,
    DOMAIN,
    KEEP_AWAKE_LEASE_SECONDS,
    KEEP_AWAKE_RENEW_SECONDS,
    KEEP_AWAKE_RETRY_SECONDS,
    SLEEP_CAUSES,
    SLEEP_FIRMWARE_MIN,
    SLEEP_MAX_SECONDS,
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_COUNTDOWN,
    SLEEP_TIME_JITTER_SECONDS,
    STATUS_BATTERY_LOW,
    STATUS_BATTERY_LOW_LAST_TIME,
    STATUS_BATTERY_LOW_LAST_V,
    STATUS_BATTERY_PROTECT,
    STATUS_BATTERY_PROTECT_TIME,
    STATUS_BATTERY_PROTECT_V,
    STATUS_KEEP_AWAKE_S,
    STATUS_SHORT_WAKE,
    STATUS_SLEEP_CAUSE,
    STATUS_SLEEP_IN_S,
    STATUS_SLEEP_STATE,
    STATUS_WAKE_AFTER_S,
)
from .exceptions import (
    MeatPiApiAuthError,
    MeatPiApiCertificateError,
    MeatPiApiConnectionError,
    MeatPiApiError,
)
from .helpers import api_command_error

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)

# The device's own words in a 409 of POST /api/sleep/now (the firmware's
# HTTP_API.md, section 6e8), and the message each one gets.
_REFUSAL_NEEDS_WAKE_TIME = "wake_after_s"
_REFUSAL_FIRMWARE = "firmware"


@dataclass(frozen=True)
class DeviceSleep:
    """What a device last said about sleep in its pushes."""

    # The device sends the sleep keys at all (firmware 6.0.0-beta.17).
    reported: bool = False
    # Its last push said that it goes to sleep: nothing follows until the wake.
    asleep: bool = False
    # What will put it to sleep, or did (SLEEP_CAUSES).
    cause: str = DEVICE_SLEEP_CAUSE_NONE
    # When it will go to sleep (None: nothing counts).
    sleeps_at: datetime | None = None
    # When a sleep that was asked for with a wake time ends (None: no such
    # sleep under way; the device then wakes by its battery voltage).
    wakes_at: datetime | None = None
    # Until when a keep-awake lease holds it awake (None: no lease).
    kept_awake_until: datetime | None = None
    # The wake time of a sleep that was asked for, as last reported.
    wake_after: int = 0
    # Up only to send something (a battery alert, what a rule that runs
    # while it sleeps had to send) and back in the sleep it left within
    # seconds (firmware 6.0.0-beta.18, which says so in every push). Not a
    # wake: see sleep_state().
    short_wake: bool = False
    # The battery alerts (firmware 6.0.0-beta.18): the low-battery warning
    # stands; the battery protection acted and the battery has not
    # recovered. None: the device has not sent the key (older firmware, or
    # no push carried it since Home Assistant started).
    battery_low: bool | None = None
    battery_protect: bool | None = None
    # The record of the last time the battery protection acted: the reading
    # in volts and the time in epoch seconds. 0: it never did (the time
    # alone 0: the device's clock was not set). None: not sent, as above.
    protect_volts: float | None = None
    protect_epoch: int | None = None
    # The record of the last low-battery warning since power was applied to
    # the device: the reading in volts and the time in epoch seconds. The
    # warning itself can be over before a push gets through (the battery
    # under the level at night, out of reach, and back by the morning's
    # first push, which says battery_low false): a time that is new says
    # that there was one. 0: the device has no record, and it has none any
    # more after a power cut, so a 0 does not take a known one away (see
    # _taken_low_record). None: not sent, as above.
    low_volts: float | None = None
    low_epoch: int | None = None

    @property
    def protect_time(self) -> datetime | None:
        """When the battery protection last acted (None: never, or not known)."""
        if not self.protect_epoch:
            return None
        return dt_util.utc_from_timestamp(self.protect_epoch)

    @property
    def low_time(self) -> datetime | None:
        """When the device last gave its low-battery warning (None: no record)."""
        if not self.low_epoch:
            return None
        return dt_util.utc_from_timestamp(self.low_epoch)


def _seconds(value: Any) -> int | None:
    """A count of seconds a device may claim, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= SLEEP_MAX_SECONDS:
        return None
    return int(value)


def _flag(value: Any) -> bool | None:
    """A yes or a no a device may claim, or None for anything else."""
    return value if isinstance(value, bool) else None


def _record_volts(value: Any) -> float | None:
    """The reading in a record of the battery alerts, or None for anything else.

    The records: the battery protection's last time, the last low-battery
    warning. 0 is a reading the device does send: there is no such record.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= BATTERY_RECORD_MAX_VOLTS:
        return None
    return float(value)


def _record_epoch(value: Any, now: datetime) -> int | None:
    """The time in a record of the battery alerts, or None for anything else.

    0 is a time the device does send: there is no such record, or the
    device's clock was not set when it was made.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value == 0:
        return 0
    latest = now.timestamp() + BATTERY_RECORD_TIME_AHEAD_SECONDS
    if not BATTERY_RECORD_TIME_MIN <= value <= latest:
        return None
    return int(value)


def _moment(
    previous: datetime | None, now: datetime, seconds: int,
) -> datetime | None:
    """The moment ``seconds`` from now, or None for zero.

    Two pushes that name the same moment differ by their own jitter: an
    estimate within a few seconds of the one already held is that one, so
    an entity does not write a new state with every push.
    """
    if seconds <= 0:
        return None
    moment = now + timedelta(seconds=seconds)
    if previous is not None and (
        abs((moment - previous).total_seconds()) <= SLEEP_TIME_JITTER_SECONDS
    ):
        return previous
    return moment


def _taken_keys(
    previous: DeviceSleep, status: dict[str, Any], now: datetime,
) -> DeviceSleep:
    """The cause and the times a push carries, over the ones held."""
    sleep = previous
    cause = status.get(STATUS_SLEEP_CAUSE)
    if isinstance(cause, str) and cause in SLEEP_CAUSES:
        sleep = replace(sleep, cause=cause)

    wake_after = _seconds(status.get(STATUS_WAKE_AFTER_S))
    if wake_after is not None:
        sleep = replace(sleep, wake_after=wake_after)

    in_s = _seconds(status.get(STATUS_SLEEP_IN_S))
    if in_s is not None:
        sleep = replace(sleep, sleeps_at=_moment(previous.sleeps_at, now, in_s))

    keep_s = _seconds(status.get(STATUS_KEEP_AWAKE_S))
    if keep_s is not None:
        sleep = replace(
            sleep,
            kept_awake_until=_moment(previous.kept_awake_until, now, keep_s),
        )
    return sleep


def says_short_wake(status: Any) -> bool:
    """Whether a push's status says that the device is up only to send something.

    Firmware 6.0.0-beta.18 puts ``short_wake`` into every push, the last one
    of a short wake included (``sleeping`` and ``short_wake`` together).
    Anything but a plain yes is no: a missing key is an older firmware.
    """
    return isinstance(status, dict) and status.get(STATUS_SHORT_WAKE) is True


def _taken_low_record(
    held: DeviceSleep, status: dict[str, Any], now: datetime,
) -> DeviceSleep:
    """The record of the last low-battery warning a push carries, over the one held.

    The device keeps that record while it has power and sends 0 once it
    has lost it (a power cut). A 0 leaves a time or a reading that is
    known, and is taken only where nothing is: "no record" is the device's
    word as well.
    """
    sleep = held
    volts = _record_volts(status.get(STATUS_BATTERY_LOW_LAST_V))
    if volts or (volts is not None and not held.low_volts):
        sleep = replace(sleep, low_volts=volts)

    epoch = _record_epoch(status.get(STATUS_BATTERY_LOW_LAST_TIME), now)
    if epoch or (epoch is not None and not held.low_epoch):
        sleep = replace(sleep, low_epoch=epoch)
    return sleep


def _taken_alert_keys(
    held: DeviceSleep, status: dict[str, Any], now: datetime,
) -> DeviceSleep:
    """The battery alerts a push carries, over the ones held.

    Firmware 6.0.0-beta.18. A key that is missing (a push in ``changed``
    mode, an older firmware) or that holds something else than it should
    leaves what is held.
    """
    sleep = held
    battery_low = _flag(status.get(STATUS_BATTERY_LOW))
    if battery_low is not None:
        sleep = replace(sleep, battery_low=battery_low)

    battery_protect = _flag(status.get(STATUS_BATTERY_PROTECT))
    if battery_protect is not None:
        sleep = replace(sleep, battery_protect=battery_protect)

    volts = _record_volts(status.get(STATUS_BATTERY_PROTECT_V))
    if volts is not None:
        sleep = replace(sleep, protect_volts=volts)

    epoch = _record_epoch(status.get(STATUS_BATTERY_PROTECT_TIME), now)
    if epoch is not None:
        sleep = replace(sleep, protect_epoch=epoch)
    return _taken_low_record(sleep, status, now)


def updated_sleep(previous: DeviceSleep, status: Any, now: datetime) -> DeviceSleep:
    """Fold one push's status into what is known about the device's sleep.

    Only the keys a push carries are taken: one in ``changed`` mode leaves
    out what did not change. ``sleep_state`` is the exception, the firmware
    sends it with every push. A status without it leaves a device that
    never sent one as it is (older firmware).

    ``short_wake`` (firmware 6.0.0-beta.18) is in every push as well, so it
    is read from each one and never held: a push without it is no short
    wake. The last push of a short wake says ``sleeping`` and
    ``short_wake`` together: the device is asleep then and the short wake
    is over, whatever the next start is says so itself. The battery alerts
    are the device's last word: they stay when it says that it sleeps.
    """
    if not isinstance(status, dict):
        return previous
    state = status.get(STATUS_SLEEP_STATE)
    if not previous.reported and not isinstance(state, str):
        return previous

    # A device that pushes without saying `sleeping` is awake: the firmware
    # puts the key into every push, so a missing one is an older firmware
    # put on a device that had said it sleeps. The same goes for
    # `short_wake`: without the key the Sleep state cannot stick on asleep.
    sleep = replace(
        _taken_alert_keys(_taken_keys(previous, status, now), status, now),
        reported=True,
        asleep=state == DEVICE_SLEEP_STATE_SLEEPING,
        short_wake=says_short_wake(status),
    )

    if sleep.asleep:
        # Going to sleep now: nothing counts any more, a lease is over, and
        # a wake time starts to run (it is counted from the entry). A short
        # wake (this push says so itself) goes back into the sleep it left:
        # that sleep's wake time stands, and the short wake is over.
        same_sleep = previous.asleep or sleep.short_wake
        wakes_at = previous.wakes_at if same_sleep else (
            now + timedelta(seconds=sleep.wake_after) if sleep.wake_after else None
        )
        return replace(
            sleep,
            short_wake=False,
            sleeps_at=None,
            kept_awake_until=None,
            wakes_at=wakes_at,
        )
    if sleep.cause == DEVICE_SLEEP_CAUSE_NONE:
        sleep = replace(sleep, sleeps_at=None)
    if sleep.short_wake:
        # Up for seconds, only to send something: still in the sleep it
        # left, whose wake time stands.
        return sleep
    return replace(sleep, wakes_at=None)


def sleep_state(sleep: DeviceSleep, online: bool | None) -> str | None:
    """The Sleep state sensor's value.

    ``asleep`` only when the device said so itself. A device that went
    quiet without a word (out of range, power cut, its last push lost) is
    not known to be asleep: the state is unknown then, and the Connected
    sensor says that it is away.

    A short wake (firmware 6.0.0-beta.18) is not a wake: the device is up
    for seconds, only to send something, and goes back into the sleep it
    left. It stays ``asleep`` until the device says that the wake has
    become a normal one, so nothing that waits for ``awake`` reads a
    battery alert as the car coming back.
    """
    if not sleep.reported:
        return None
    if sleep.asleep or sleep.short_wake:
        return SLEEP_STATE_ASLEEP
    if online is False:
        return None
    if sleep.cause != DEVICE_SLEEP_CAUSE_NONE:
        return SLEEP_STATE_COUNTDOWN
    return SLEEP_STATE_AWAKE


def _not_supported(err: MeatPiApiError) -> bool:
    """The firmware has no such route (before 6.0.0-beta.17)."""
    return err.status in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED)


def _not_supported_error() -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="sleep_not_supported",
        translation_placeholders={"minimum": SLEEP_FIRMWARE_MIN},
    )


def sleep_request_error(
    hass: HomeAssistant, entry: MeatPiConfigEntry, err: MeatPiApiError,
) -> HomeAssistantError:
    """The error a refused or failed sleep request ends with, in plain words."""
    if _not_supported(err):
        return _not_supported_error()
    if err.status == HTTPStatus.CONFLICT:
        body = err.body or ""
        if _REFUSAL_NEEDS_WAKE_TIME in body:
            key = "sleep_needs_wake_time"
        elif _REFUSAL_FIRMWARE in body:
            key = "sleep_firmware_busy"
        else:
            key = "sleep_already_asleep"
        return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
    return api_command_error(hass, entry, err)


async def async_request_sleep(
    hass: HomeAssistant, entry: MeatPiConfigEntry, wake_after: int | None = None,
) -> None:
    """Put the device to sleep, with a wake time (seconds) or without one.

    Whoever asks for a sleep no longer wants the device kept awake: a lease
    Home Assistant holds is given up first (the device ends its own with
    the sleep), or it would be set again at the device's next push.
    """
    runtime = entry.runtime_data
    api = runtime.api
    if api is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="api_not_available",
        )
    try:
        await api.async_sleep(wake_after)
    except MeatPiApiError as err:
        raise sleep_request_error(hass, entry, err) from err
    if runtime.keep_awake is not None:
        runtime.keep_awake.async_give_up()
    _LOGGER.info(
        "%s was asked to go to sleep%s",
        entry.title,
        f", to wake after {wake_after} s" if wake_after else "",
    )


class KeepAwake:
    """The keep-awake lease Home Assistant holds on one device."""

    def __init__(self, hass: HomeAssistant, entry: MeatPiConfigEntry) -> None:
        """Start with nothing wanted."""
        self._hass = hass
        self._entry = entry
        self._wanted = False
        self._until: datetime | None = None
        self._poll = True
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._last_attempt = 0.0  # monotonic seconds of the last request
        self._renewing = False
        self._unsupported_logged = False
        self._listeners: list[Callable[[], None]] = []

    @property
    def wanted(self) -> bool:
        """Whether Home Assistant wants the device kept awake."""
        return self._wanted

    @property
    def until(self) -> datetime | None:
        """Until when (None: until it is switched off)."""
        return self._until

    @property
    def poll(self) -> bool:
        """Whether the car stays polled while the device is kept awake."""
        return self._poll

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` whenever wanted, until or poll changes."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    async def async_start(
        self, duration: timedelta | None = None, *, poll: bool = True,
    ) -> None:
        """Want the device kept awake, for ``duration`` or until stopped.

        ``poll``: the car stays polled meanwhile (every lease says so). Off,
        the device is kept awake and its own pause under the sleep voltage
        stays.

        The lease is asked for now. A device that cannot be reached at this
        moment (asleep, away) is not an error: the lease is set when it
        pushes next. Raises a translated HomeAssistantError when the device
        asks for its admin password or its firmware has no sleep requests;
        nothing is wanted then.
        """
        self._wanted = True
        self._until = dt_util.utcnow() + duration if duration is not None else None
        self._poll = poll
        if self._unsub_timer is None:
            self._unsub_timer = async_track_time_interval(
                self._hass,
                self._async_tick,
                timedelta(seconds=KEEP_AWAKE_RENEW_SECONDS),
            )
        self._notify()
        try:
            await self._async_renew()
        except HomeAssistantError:
            self.async_give_up()
            raise

    async def async_stop(self) -> None:
        """No longer want it, and end the device's lease now.

        Best effort on the device's side: one that cannot be reached lets
        its lease run out by itself, minutes later.
        """
        was_wanted = self._wanted
        self.async_give_up()
        api = self._entry.runtime_data.api
        if not was_wanted or api is None:
            return
        try:
            await api.async_keep_awake_end()
        except (MeatPiApiAuthError, MeatPiApiCertificateError) as err:
            raise api_command_error(self._hass, self._entry, err) from err
        except MeatPiApiError as err:
            _LOGGER.debug(
                "%s: the keep-awake lease could not be ended (%s); it runs out "
                "by itself",
                self._entry.title,
                err,
            )

    @callback
    def async_give_up(self) -> None:
        """No longer want it, without a word to the device."""
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        if not self._wanted and self._until is None:
            return
        self._wanted = False
        self._until = None
        self._poll = True
        self._notify()

    @callback
    def async_shutdown(self) -> None:
        """The entry is unloaded: stop the timer, tell nobody."""
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self._listeners.clear()

    @callback
    def async_on_push(self) -> None:
        """The device pushed: it is reachable, set a lease it does not hold.

        After its restart, or when the last request did not get through,
        the device reports a lease that is gone or about to run out. At
        most one request every KEEP_AWAKE_RETRY_SECONDS.
        """
        if not self._wanted or self._renewing:
            return
        if time.monotonic() - self._last_attempt < KEEP_AWAKE_RETRY_SECONDS:
            return
        sleep = self._entry.runtime_data.coordinator.sleep
        if sleep.asleep:
            return
        held_until = sleep.kept_awake_until
        if held_until is not None and (
            held_until - dt_util.utcnow()
        ).total_seconds() > KEEP_AWAKE_LEASE_SECONDS - KEEP_AWAKE_RENEW_SECONDS:
            return
        self._hass.async_create_task(self._async_renew_quietly())

    async def _async_tick(self, _now: datetime) -> None:
        await self._async_renew_quietly()

    async def _async_renew_quietly(self) -> None:
        """A renewal nobody waits for: what goes wrong is logged, not raised."""
        try:
            await self._async_renew()
        except HomeAssistantError as err:
            _LOGGER.debug("%s: keep awake not renewed (%s)", self._entry.title, err)

    def _lease_seconds(self) -> int:
        """The lease to ask for now: 0 when the wanted time is over."""
        if self._until is None:
            return KEEP_AWAKE_LEASE_SECONDS
        left = int((self._until - dt_util.utcnow()).total_seconds())
        return max(0, min(KEEP_AWAKE_LEASE_SECONDS, left))

    async def _async_renew(self) -> None:
        """Ask the device for the lease once.

        Raises a translated HomeAssistantError for a device that asks for
        its admin password or has no sleep requests; a device that is away,
        or going to sleep, is left for the next push.
        """
        if not self._wanted or self._renewing:
            return
        seconds = self._lease_seconds()
        if seconds <= 0:
            # the time asked for is over: the last lease ends with it
            self.async_give_up()
            return
        runtime = getattr(self._entry, "runtime_data", None)
        api = runtime.api if runtime is not None else None
        if api is None:
            return
        self._renewing = True
        self._last_attempt = time.monotonic()
        try:
            await api.async_keep_awake(seconds, poll=self._poll)
        except MeatPiApiConnectionError as err:
            _LOGGER.debug(
                "%s: keep awake waits for the device (%s)", self._entry.title, err,
            )
        except (MeatPiApiAuthError, MeatPiApiCertificateError) as err:
            # the user is asked for the password, or about the device's
            # certificate (the helper starts that)
            raise api_command_error(self._hass, self._entry, err) from err
        except MeatPiApiError as err:
            if _not_supported(err):
                if not self._unsupported_logged:
                    self._unsupported_logged = True
                    _LOGGER.warning(
                        "%s cannot be kept awake by Home Assistant: its "
                        "firmware has no sleep requests (needs %s)",
                        self._entry.title,
                        SLEEP_FIRMWARE_MIN,
                    )
                raise _not_supported_error() from err
            # a 409: the device is going to sleep on somebody's word
            _LOGGER.debug(
                "%s: keep awake refused for now (%s)", self._entry.title, err,
            )
        finally:
            self._renewing = False
