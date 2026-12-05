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
    STATUS_KEEP_AWAKE_S,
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


def _seconds(value: Any) -> int | None:
    """A count of seconds a device may claim, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= SLEEP_MAX_SECONDS:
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


def updated_sleep(previous: DeviceSleep, status: Any, now: datetime) -> DeviceSleep:
    """Fold one push's status into what is known about the device's sleep.

    Only the keys a push carries are taken: one in ``changed`` mode leaves
    out what did not change. ``sleep_state`` is the exception, the firmware
    sends it with every push. A status without it leaves a device that
    never sent one as it is (older firmware).
    """
    if not isinstance(status, dict):
        return previous
    state = status.get(STATUS_SLEEP_STATE)
    if not previous.reported and not isinstance(state, str):
        return previous

    # A device that pushes without saying `sleeping` is awake: the firmware
    # puts the key into every push, so a missing one is an older firmware
    # put on a device that had said it sleeps.
    sleep = replace(
        _taken_keys(previous, status, now),
        reported=True,
        asleep=state == DEVICE_SLEEP_STATE_SLEEPING,
    )

    if sleep.asleep:
        # Going to sleep now: nothing counts any more, a lease is over, and
        # a wake time starts to run (it is counted from the entry).
        wakes_at = previous.wakes_at if previous.asleep else (
            now + timedelta(seconds=sleep.wake_after) if sleep.wake_after else None
        )
        return replace(sleep, sleeps_at=None, kept_awake_until=None, wakes_at=wakes_at)
    if sleep.cause == DEVICE_SLEEP_CAUSE_NONE:
        sleep = replace(sleep, sleeps_at=None)
    return replace(sleep, wakes_at=None)


def sleep_state(sleep: DeviceSleep, online: bool | None) -> str | None:
    """The Sleep state sensor's value.

    ``asleep`` only when the device said so itself. A device that went
    quiet without a word (out of range, power cut, its last push lost) is
    not known to be asleep: the state is unknown then, and the Connected
    sensor says that it is away.
    """
    if not sleep.reported:
        return None
    if sleep.asleep:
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
