"""Trouble codes: the car's diagnostic trouble codes as the device reads them.

Firmware 6 reads the car's trouble codes by itself (OBD modes 03, 07 and
0A, or J1939 on a truck) every ``dtc_scan_period_min`` while ``dtc_enabled``
is on, and keeps the last scan as a report: ``GET /api/autopid/dtc``. ``POST
/api/autopid/dtc/scan`` starts a scan now; it only reads. The device also
has a route that clears the codes: Home Assistant does not use it.

This module holds what Home Assistant makes of that:

- :func:`parse_dtc_answer`: the device's answer, read defensively (any
  field may be missing or hold something else) and bounded;
- :class:`TroubleCodes`: the report of one device. It is asked for only
  while the device shows itself awake: at a push, never on a timer of its
  own that could find it asleep. Once every DTC_REFRESH_SECONDS, soon after
  the device comes back, and every DTC_SCAN_FOLLOW_SECONDS while a scan
  runs (for a bounded time). A code that was not in the last valid report
  is announced on the event bus (EVENT_DTC), once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http import HTTPStatus
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HassJob, HassJobType, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_RECORD_TIME_AHEAD_SECONDS,
    BATTERY_RECORD_TIME_MIN,
    DOMAIN,
    DTC_CODE_MAX_LENGTH,
    DTC_CONNECT_DELAY_SECONDS,
    DTC_DESCRIPTION_MAX_LENGTH,
    DTC_ECU_MAX_LENGTH,
    DTC_KIND_MAX_LENGTH,
    DTC_MAX_ITEMS,
    DTC_REFRESH_SECONDS,
    DTC_SCAN_FOLLOW_MAX,
    DTC_SCAN_FOLLOW_SECONDS,
    EVENT_DTC,
)
from .exceptions import (
    MeatPiApiAuthError,
    MeatPiApiCertificateError,
    MeatPiApiConnectionError,
    MeatPiApiError,
)
from .helpers import (
    api_command_error,
    note_device_auth_required,
    note_device_certificate_changed,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime

    from homeassistant.core import HomeAssistant

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)

# The arrays of codes by kind, read when a report has no `items` list.
_KIND_ARRAYS = ("stored", "pending", "permanent")


@dataclass(frozen=True)
class TroubleCode:
    """One code of one control unit, as a report lists it."""

    code: str
    kind: str | None = None
    ecu: str | None = None
    description: str | None = None

    @property
    def key(self) -> tuple[str, str | None, str | None]:
        """What makes it this code: the code, its kind and its control unit."""
        return (self.code, self.kind, self.ecu)

    def as_dict(self) -> dict[str, str | None]:
        """The code as an attribute and an event carry it."""
        return {
            "code": self.code,
            "kind": self.kind,
            "ecu": self.ecu,
            "description": self.description,
        }


@dataclass(frozen=True)
class DtcReport:
    """What the device said about the car's trouble codes."""

    # The device reads trouble codes at all (its `dtc_enabled` setting).
    enabled: bool | None = None
    # A scan is under way.
    scanning: bool = False
    # A scan has finished since the device started: before it, nothing is
    # known about the codes (not "no codes").
    valid: bool = False
    # When the scan of this report was made (None: not known).
    scanned_at: datetime | None = None
    mil: bool | None = None
    ecus: int | None = None
    codes: tuple[TroubleCode, ...] = field(default_factory=tuple)
    # Why the last scan found nothing, in the device's words ("no ECU
    # response (ignition on?)" with the ignition off); None after a scan
    # that worked.
    error: str | None = None

    @property
    def count(self) -> int:
        """The number of distinct codes, whatever kind and control unit."""
        return len({code.code for code in self.codes})


def _text(value: Any, limit: int) -> str | None:
    """A short printable text a device may send, or None for anything else."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > limit or not stripped.isprintable():
        return None
    return stripped


def _count(value: Any) -> int | None:
    """A count a device may claim, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= DTC_MAX_ITEMS else None


def _scan_time(value: Any) -> datetime | None:
    """The time of a scan (epoch seconds); None for 0 and anything absurd."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    latest = time.time() + BATTERY_RECORD_TIME_AHEAD_SECONDS
    if not BATTERY_RECORD_TIME_MIN <= value <= latest:
        return None
    return dt_util.utc_from_timestamp(int(value))


def _ecu(item: dict[str, Any]) -> str | None:
    """The control unit a code came from: its header, or a J1939 source address."""
    ecu = _text(item.get("ecu"), DTC_ECU_MAX_LENGTH)
    if ecu is not None:
        return ecu
    source = item.get("sa")
    if isinstance(source, int) and not isinstance(source, bool) and 0 <= source <= 255:
        return f"SA {source}"
    return None


def _descriptions(report: dict[str, Any]) -> dict[str, str]:
    """The descriptions the device's code databases had for the codes."""
    raw = report.get("desc")
    if not isinstance(raw, dict):
        return {}
    descriptions: dict[str, str] = {}
    for code, text in list(raw.items())[:DTC_MAX_ITEMS]:
        description = _text(text, DTC_DESCRIPTION_MAX_LENGTH * 4)
        if isinstance(code, str) and description is not None:
            descriptions[code.strip()] = description[:DTC_DESCRIPTION_MAX_LENGTH]
    return descriptions


def _raw_items(report: dict[str, Any]) -> list[tuple[Any, str | None]]:
    """The listed codes with the kind each array gives them.

    The `items` list when the report has one; else the `stored`, `pending`
    and `permanent` arrays (codes as text, or as objects).
    """
    items = report.get("items")
    if isinstance(items, list):
        return [(item, None) for item in items[:DTC_MAX_ITEMS]]
    listed: list[tuple[Any, str | None]] = []
    for kind in _KIND_ARRAYS:
        array = report.get(kind)
        if isinstance(array, list):
            listed.extend((item, kind) for item in array[:DTC_MAX_ITEMS])
    return listed[:DTC_MAX_ITEMS]


def _codes(report: dict[str, Any]) -> tuple[TroubleCode, ...]:
    """The codes of a report, each (code, kind, control unit) once."""
    descriptions = _descriptions(report)
    codes: dict[tuple[str, str | None, str | None], TroubleCode] = {}
    for raw, array_kind in _raw_items(report):
        item = raw if isinstance(raw, dict) else {"code": raw}
        code = _text(item.get("code"), DTC_CODE_MAX_LENGTH)
        if code is None:
            continue
        kind = _text(item.get("kind"), DTC_KIND_MAX_LENGTH) or array_kind
        found = TroubleCode(
            code=code,
            kind=kind,
            ecu=_ecu(item),
            description=descriptions.get(code),
        )
        codes.setdefault(found.key, found)
    return tuple(codes.values())


def parse_dtc_answer(body: Any) -> DtcReport | None:
    """Read the answer of GET /api/autopid/dtc; None when it is not one.

    Any field may be missing: a report without ``valid: true`` is a device
    that has not finished a scan since it started, and its codes are not
    known.
    """
    if not isinstance(body, dict):
        return None
    raw_report = body.get("report")
    report: dict[str, Any] = raw_report if isinstance(raw_report, dict) else {}
    enabled = body.get("enabled")
    mil = report.get("mil")
    return DtcReport(
        enabled=enabled if isinstance(enabled, bool) else None,
        scanning=body.get("scanning") is True,
        valid=report.get("valid") is True,
        scanned_at=_scan_time(report.get("ts")),
        mil=mil if isinstance(mil, bool) else None,
        ecus=_count(report.get("ecus")),
        codes=_codes(report),
        error=_text(report.get("error"), 120),
    )


def _scan_error(
    hass: HomeAssistant, entry: MeatPiConfigEntry, err: MeatPiApiError,
) -> HomeAssistantError:
    """The error a refused scan ends with, in plain words."""
    if err.status == HTTPStatus.FORBIDDEN:
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="dtc_scan_disabled",
        )
    if err.status == HTTPStatus.CONFLICT:
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="dtc_scan_busy",
        )
    if err.status in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="dtc_not_supported",
        )
    return api_command_error(hass, entry, err)


class TroubleCodes:
    """The trouble code report of one device, and the codes that are new."""

    def __init__(self, hass: HomeAssistant, entry: MeatPiConfigEntry) -> None:
        """Start with nothing known."""
        self._hass = hass
        self._entry = entry
        self.report: DtcReport | None = None
        # The device's answer as it came (diagnostics) and when.
        self.raw: dict[str, Any] | None = None
        self.fetched_at: datetime | None = None
        # The codes of the last valid report (None: none seen yet).
        self._known: frozenset[tuple[str, str | None, str | None]] | None = None
        self._next_due = 0.0  # monotonic seconds; 0: at the next push
        self._fetching = False
        self._follows_left = 0
        self._unsub_follow: CALLBACK_TYPE | None = None
        self._listeners: list[Callable[[], None]] = []

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` whenever a report was read."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def async_seed_known(self, codes: Iterable[TroubleCode]) -> None:
        """Take the codes known before a restart as the ones not to announce.

        The Trouble codes sensor hands them over from its last state. Only
        while no report was read since: a report is the better word.
        """
        if self._known is None:
            self._known = frozenset(code.key for code in codes)

    @callback
    def async_shutdown(self) -> None:
        """The entry is unloaded: stop the timer, tell nobody."""
        self._cancel_follow()
        self._listeners.clear()

    def _supported(self) -> bool:
        runtime = getattr(self._entry, "runtime_data", None)
        return (
            runtime is not None
            and runtime.api is not None
            and runtime.capabilities.trouble_codes
            and not runtime.auth_required
            and not runtime.certificate_changed
        )

    def _awake(self) -> bool:
        """The device can be asked now: it pushes, and it said no sleep."""
        if not self._supported():
            return False
        coordinator = self._entry.runtime_data.coordinator
        sleep = coordinator.sleep
        return (
            coordinator.device_online is True
            and not sleep.asleep
            and not sleep.short_wake
        )

    @callback
    def async_on_push(self, *, came_back: bool) -> None:
        """The device pushed: read its report when that is due.

        ``came_back``: this push ended a silence (or is the first one of a
        normal wake after a short one). The report is then read soon,
        whatever time is left of the usual wait: the device may have
        scanned while it was away from Home Assistant.
        """
        if not self._awake() or self._fetching:
            return
        now = time.monotonic()
        if came_back:
            self._next_due = min(self._next_due, now + DTC_CONNECT_DELAY_SECONDS)
        if now < self._next_due:
            return
        self._hass.async_create_task(
            self._async_fetch(), f"{DOMAIN} trouble codes {self._entry.entry_id}",
        )

    async def async_scan(self) -> None:
        """Ask the device to scan now; follow the scan until it is over.

        Raises a translated HomeAssistantError for a device that refuses:
        trouble codes switched off on it (403), a scan or another job on the
        car's bus under way (409), its password, a connection that fails.
        """
        runtime = self._entry.runtime_data
        api = runtime.api
        if api is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="api_not_available",
            )
        try:
            await api.async_start_dtc_scan()
        except MeatPiApiConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except MeatPiApiError as err:
            raise _scan_error(self._hass, self._entry, err) from err
        _LOGGER.info("%s was asked to scan the car's trouble codes", self._entry.title)
        self._follows_left = DTC_SCAN_FOLLOW_MAX
        self._schedule_follow()

    @callback
    def _cancel_follow(self) -> None:
        if self._unsub_follow is not None:
            self._unsub_follow()
            self._unsub_follow = None

    @callback
    def _schedule_follow(self) -> None:
        """Read the report again in a little while: a scan runs."""
        self._cancel_follow()
        if self._follows_left <= 0:
            return
        self._follows_left -= 1
        self._unsub_follow = async_call_later(
            self._hass,
            DTC_SCAN_FOLLOW_SECONDS,
            HassJob(
                self._async_follow,
                f"{DOMAIN} trouble code scan follow-up",
                job_type=HassJobType.Coroutinefunction,
                cancel_on_shutdown=True,
            ),
        )

    async def _async_follow(self, _now: datetime) -> None:
        self._unsub_follow = None
        if self._awake() and not self._fetching:
            await self._async_fetch()

    async def _async_fetch(self) -> None:
        """Read the report once. Never raises."""
        runtime = getattr(self._entry, "runtime_data", None)
        api = runtime.api if runtime is not None else None
        if api is None or self._fetching:
            return
        self._fetching = True
        # A device that does not answer is not asked again before the
        # usual wait is over: no request at every push.
        self._next_due = time.monotonic() + DTC_REFRESH_SECONDS
        try:
            body = await api.async_get_dtc()
        except MeatPiApiConnectionError as err:
            _LOGGER.debug("%s: trouble codes not read (%s)", self._entry.title, err)
            return
        except MeatPiApiAuthError:
            note_device_auth_required(self._hass, self._entry)
            return
        except MeatPiApiCertificateError as err:
            note_device_certificate_changed(self._hass, self._entry, err.got)
            return
        except MeatPiApiError as err:
            _LOGGER.debug("%s: trouble codes not read (%s)", self._entry.title, err)
            return
        finally:
            self._fetching = False
        self._take(body)

    @callback
    def _take(self, body: Any) -> None:
        """Keep a report that was read, announce its new codes, tell the entities."""
        report = parse_dtc_answer(body)
        if report is None:
            _LOGGER.debug("%s: the trouble code answer is no report", self._entry.title)
            return
        was_scanning = self.report is not None and self.report.scanning
        self.report = report
        self.raw = body if isinstance(body, dict) else None
        self.fetched_at = dt_util.utcnow()
        if report.valid:
            self._announce_new(report)
        if report.scanning:
            # A scan the device started by itself is followed as one that
            # was asked for, and as long: a device that says it scans for
            # ever is read at the usual pace after that.
            if not was_scanning and self._unsub_follow is None and not self._follows_left:
                self._follows_left = DTC_SCAN_FOLLOW_MAX
            if self._follows_left > 0:
                self._next_due = time.monotonic() + DTC_SCAN_FOLLOW_SECONDS
                if self._unsub_follow is None:
                    self._schedule_follow()
        else:
            self._follows_left = 0
            self._cancel_follow()
        for listener in list(self._listeners):
            listener()

    @callback
    def _announce_new(self, report: DtcReport) -> None:
        """Fire EVENT_DTC for each code that was not in the last valid report.

        The first valid report a Home Assistant start sees is not compared
        with anything, unless the sensor handed over what it showed before
        (async_seed_known): its codes are the ones there are, not new ones.
        """
        known = self._known
        self._known = frozenset(code.key for code in report.codes)
        if known is None:
            return
        new = [code for code in report.codes if code.key not in known]
        if not new:
            return
        devices = dr.async_entries_for_config_entry(
            dr.async_get(self._hass), self._entry.entry_id,
        )
        device_id = devices[0].id if devices else None
        for code in new:
            _LOGGER.info(
                "%s reports a new trouble code: %s%s",
                self._entry.title,
                code.code,
                f" ({code.description})" if code.description else "",
            )
            self._hass.bus.async_fire(
                EVENT_DTC, {"device_id": device_id, **code.as_dict()},
            )
