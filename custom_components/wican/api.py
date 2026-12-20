"""Client for the HTTP API of MeatPi devices (WiCAN firmware V6+).

Telemetry always arrives via webhook push (the only channel legacy firmware
has). This client is the *control and discovery* channel: it probes whether
the device exposes the V6 ``/api/*`` surface, learns which firmware
components are present (the capability set), and executes control actions
such as reboot or time sync.

The probe is deliberately forgiving: any failure yields legacy capabilities,
never an exception, so a pre-V6 device — or an unreachable one — simply gets
no control entities and everything else behaves exactly as before.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from http import HTTPStatus
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, Fingerprint, ServerFingerprintMismatch
from yarl import URL

from .const import (
    API_AUTH_TOKEN_PATH,
    API_DTC_PATH,
    API_DTC_SCAN_PATH,
    API_LEVEL_LEGACY,
    API_LEVEL_V6,
    API_PROBE_TIMEOUT,
    API_REQUEST_TIMEOUT,
    API_RESTART_PATH,
    API_RTC_SYNC_PATH,
    API_SETTINGS_PATH,
    API_SLEEP_KEEP_AWAKE_PATH,
    API_SLEEP_NOW_PATH,
    API_SLEEP_PATH,
    API_STATUS_PATH,
    AUTH_PREFLIGHT_TIMEOUT,
    AUTH_TOKEN_MAX_LENGTH,
    FS_DOWNLOAD_PATH,
    FS_LIST_PATH,
    GPX_PAGE_BYTES,
    HISTORY_EXPORT_PAGE_BYTES,
    CLOCK_JOURNAL_MAX_BYTES,
    CLOCK_JOURNAL_PATH,
    LOGGER_EXPORT_PATH,
    LOGGER_GPX_PATH,
    LOGGER_STATUS_PATH,
    MAX_API_COMPONENT_NAME_LENGTH,
    MAX_API_COMPONENTS,
    MAX_API_ERROR_BODY_CHARS,
    MAX_API_RESPONSE_BYTES,
    COMPONENT_AUTOPID,
    COMPONENT_SLEEP_MANAGER,
    SLEEP_REQUEST_BY,
    SLEEP_REQUESTS_PROBE_KEY,
)
from .device_tls import secure_url
from .exceptions import (
    MeatPiApiAuthError,
    MeatPiApiCertificateError,
    MeatPiApiConnectionError,
    MeatPiApiError,
    MeatPiApiHttpsRequiredError,
)
from .helpers import async_read_capped

if TYPE_CHECKING:
    from collections.abc import Mapping

    from aiohttp import ClientResponse, ClientSession

_LOGGER = logging.getLogger(__name__)

# The answers that send a request on to another address.
_REDIRECTS = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    },
)


@dataclass
class LogExportPage:
    """One page of the device's params log export (history catch-up)."""

    rows: list[Any] = field(default_factory=list)  # raw rows; history.py validates
    cursor: str | None = None  # the device's resume cursor, None when absent
    more: bool = False  # the device says: call again at once
    files: list[str] = field(default_factory=list)  # the files the rows came from
    unsupported_format: bool = False  # the params stream is not jsonl/csv (400)


_GPX_TRAILER = re.compile(r'<!-- cursor="([^"]*)" more="(true|false)" points="(\d+)" -->')


@dataclass
class GpxPage:
    """One GPX document from the device (the GPS track, 2026-11-06)."""

    text: str = ""
    cursor: str | None = None  # where the device's scan stopped
    more: bool = False  # the device has more points past the cursor
    points: int = 0
    unsupported_format: bool = False


@dataclass(frozen=True)
class DeviceCapabilities:
    """What a running device can do, learned from the capability probe."""

    api_level: int = API_LEVEL_LEGACY
    components: frozenset[str] = field(default_factory=frozenset)
    # The firmware takes sleep requests (keep awake, sleep now, a wake
    # time: 6.0.0-beta.17). Read from GET /api/sleep, not from a version.
    sleep_requests: bool = False
    # The firmware keeps a report of the car's trouble codes and scans on
    # request (GET /api/autopid/dtc). Read from that route, not a version.
    trouble_codes: bool = False

    @property
    def has_http_api(self) -> bool:
        """Return True when the device exposes the V6 control API."""
        return self.api_level >= API_LEVEL_V6

    def has_component(self, name: str) -> bool:
        """Return True when the named firmware component is present."""
        return name in self.components


LEGACY_CAPABILITIES = DeviceCapabilities()


def bearer_headers(secret: str | None) -> dict[str, str]:
    """The header that carries a device's app token (or password).

    Empty without a secret. It is put on single requests to the device's
    own addresses, never on the session: the session also talks to GitHub.
    """
    return {"Authorization": f"Bearer {secret}"} if secret else {}


class MeatPiApiClient:
    """Minimal async client for the MeatPi device HTTP API.

    Uses the injected shared Home Assistant aiohttp session (never creates
    its own) and raises :class:`MeatPiApiError` for any transport or HTTP
    failure so callers have exactly one error surface to handle.
    """

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        *,
        token: str | None = None,
        fingerprint: bytes | None = None,
    ) -> None:
        """Initialize the client against a device base URL (http://host[:port]).

        ``token`` is the app token of a device with an admin password: it
        goes with every request of this client, to this device only (the
        session is Home Assistant's shared one and stays without it).

        ``fingerprint`` is the SHA-256 of the certificate kept for the
        device (device_tls.py). With it the client speaks https to the
        device's port 443, and a request is made only when the certificate
        of the connection has that fingerprint. Without it the client
        speaks plain http, as it always did.
        """
        self._session = session
        self._base = secure_url(base_url) if fingerprint else URL(base_url)
        self._token = token
        self._ssl = Fingerprint(fingerprint) if fingerprint else None

    @property
    def base_url(self) -> str:
        """Return the device base URL this client talks to."""
        return str(self._base)

    async def _request_text(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        request_timeout: float = API_REQUEST_TIMEOUT,
        max_bytes: int = MAX_API_RESPONSE_BYTES,
        secret: str | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> tuple[str, Mapping[str, str]]:
        """Perform one API request; return the body text and headers.

        ``secret`` replaces the client's app token for this one request
        (the admin password, when a token is asked for).

        Raises MeatPiApiConnectionError on transport failures/timeouts,
        MeatPiApiAuthError on a 401 (the device asks for its password or
        refused the token), MeatPiApiCertificateError when the device
        shows another certificate than the kept one (the request is not
        sent), MeatPiApiHttpsRequiredError when the device sends plain
        http on to https, and MeatPiApiError (with ``status``) on every
        other HTTP-level error.
        """
        url = self._base.with_path(path)
        if params:
            url = url.with_query(params)
        # A redirect is never followed: a device that sends plain http on
        # to https wants its certificate learned first, and a request that
        # carries the app token does not travel to an address the answer
        # names.
        extra: dict[str, Any] = {"allow_redirects": False}
        if headers := bearer_headers(secret or self._token):
            extra["headers"] = headers
        if json_body is not None:
            extra["json"] = dict(json_body)
        if self._ssl is not None:
            extra["ssl"] = self._ssl
        try:
            async with asyncio.timeout(request_timeout):
                response = await self._session.request(method, url, **extra)
                # A glitching or hostile device must not be able to balloon
                # memory with a giant body: an honest declared length is
                # refused before any read, and a chunked body (no length)
                # is streamed so the read stops at the cap.
                raw = await async_read_capped(response, max_bytes)
                if raw is None:
                    raise MeatPiApiError(
                        f"Device API {method} {path} response too large "
                        f"(> {max_bytes} bytes)",
                    )
                text = raw.decode("utf-8", errors="replace")
                self._raise_for_answer(
                    f"Device API {method} {path}", response, text,
                )
                return text, response.headers
        except TimeoutError as err:
            raise MeatPiApiConnectionError(
                f"Device API {method} {path} timed out after {request_timeout}s",
            ) from err
        except ServerFingerprintMismatch as err:
            # Not "the device is away": something answered, with another
            # certificate. The request was not sent.
            raise MeatPiApiCertificateError(
                f"Device API {method} {path}: the device shows another "
                "certificate than the one kept for it",
                got=err.got.hex(),
            ) from err
        except (ClientError, ValueError, UnicodeDecodeError) as err:
            raise MeatPiApiConnectionError(
                f"Device API {method} {path} failed: {err}",
            ) from err

    def _raise_for_answer(
        self, what: str, response: ClientResponse, text: str,
    ) -> None:
        """Raise for an answer that is not the answer to the request.

        A 401 (MeatPiApiAuthError), a redirect (MeatPiApiHttpsRequiredError
        when the device sends plain http on to https, MeatPiApiError for
        any other) and every status from 400 up (MeatPiApiError with the
        status and the start of the body).
        """
        status = response.status
        if status == HTTPStatus.UNAUTHORIZED:
            raise MeatPiApiAuthError(
                f"{what}: the device asks for its admin password (HTTP 401)",
                status=status,
            )
        if status in _REDIRECTS:
            target = response.headers.get("Location", "")
            if target.startswith("https://") and self._ssl is None:
                raise MeatPiApiHttpsRequiredError(
                    f"{what}: the device sends plain http on to https "
                    f"(HTTP {status})",
                    status=status,
                )
            raise MeatPiApiError(
                f"{what}: the device sent the request on (HTTP {status})",
                status=status,
            )
        if status >= HTTPStatus.BAD_REQUEST:
            raise MeatPiApiError(
                f"{what} failed with HTTP {status}: {text[:200]}",
                status=status,
                body=text[:MAX_API_ERROR_BODY_CHARS],
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        request_timeout: float = API_REQUEST_TIMEOUT,
    ) -> Any:
        """Perform one API request and return the decoded JSON body (or None).

        Parses tolerantly instead of trusting the Content-Type header; a
        non-JSON body (e.g. a legacy web UI answering the probe) simply
        yields None.
        """
        text, _ = await self._request_text(
            method, path, request_timeout=request_timeout,
        )
        try:
            return json.loads(text)
        except ValueError:
            return None

    async def async_probe(self) -> DeviceCapabilities | None:
        """Probe the device for its API level and firmware components.

        A V6 device is recognized by the ``bits`` object in ``GET
        /api/status``; the component list then comes from ``GET
        /api/settings``.

        Returns None when the device could not be reached at all (asleep,
        offline, mid-reboot) — the caller keeps its last-known capabilities.
        A reachable device that answers anything other than the V6 shape
        (HTTP error, HTML page, legacy JSON) is a *positive* legacy signal
        and yields legacy capabilities.

        One answer is neither: a 401. Only firmware V6 has the admin
        password, so the device is V6 and reachable, and it wants its
        password or refused the app token. That raises MeatPiApiAuthError
        (the caller keeps its last-known capabilities and asks the user).
        Until 2026-11-29 it was read as legacy firmware, which took the
        control entities and the history catch-up away without a word
        (GitHub issue #1106).

        Two more answers are neither, since firmware 6.0.0-beta.18: a
        device that sends plain http on to https (MeatPiApiHttpsRequiredError:
        its certificate has to be learned) and one that shows another
        certificate than the kept one (MeatPiApiCertificateError: the user
        is asked). Nothing else is raised.
        """
        try:
            status = await self._request(
                "GET", API_STATUS_PATH, request_timeout=API_PROBE_TIMEOUT,
            )
        except MeatPiApiConnectionError as err:
            _LOGGER.debug(
                "Capability probe of %s: device unreachable (%s)", self._base, err,
            )
            return None
        except MeatPiApiAuthError:
            _LOGGER.debug(
                "Capability probe of %s: the device asks for its password",
                self._base,
            )
            raise
        except (MeatPiApiHttpsRequiredError, MeatPiApiCertificateError) as err:
            _LOGGER.debug("Capability probe of %s: %s", self._base, err)
            raise
        except MeatPiApiError as err:
            _LOGGER.debug("Capability probe of %s: no HTTP API (%s)", self._base, err)
            return LEGACY_CAPABILITIES

        if not isinstance(status, dict) or not isinstance(status.get("bits"), dict):
            _LOGGER.debug(
                "Capability probe of %s: /api/status has no V6 shape", self._base,
            )
            return LEGACY_CAPABILITIES

        components: frozenset[str] = frozenset()
        try:
            settings = await self._request(
                "GET", API_SETTINGS_PATH, request_timeout=API_PROBE_TIMEOUT,
            )
        except MeatPiApiConnectionError as err:
            # The device flaked out between the two probe requests; report
            # unreachable so the caller keeps its last-known capabilities
            # instead of downgrading to "V6 with no components".
            _LOGGER.debug(
                "Capability probe of %s: device lost mid-probe (%s)",
                self._base,
                err,
            )
            return None
        except (
            MeatPiApiAuthError,  # the password was switched on in between
            MeatPiApiHttpsRequiredError,
            MeatPiApiCertificateError,
        ):
            raise
        except MeatPiApiError as err:
            # Still a V6 device; component-gated entities just stay absent.
            _LOGGER.debug(
                "Capability probe of %s: component list unavailable (%s)",
                self._base,
                err,
            )
        else:
            components = self._parse_components(settings)

        return await self._async_v6_capabilities(components)

    async def _async_v6_capabilities(
        self, components: frozenset[str],
    ) -> DeviceCapabilities | None:
        """The capabilities of a V6 device with these components.

        Asks one more thing of a device that has a sleep manager: whether
        its firmware takes sleep requests; and of one that has the autopid
        component: whether it keeps a trouble code report. None when the
        device was lost over such a request (the caller keeps what it knew).
        """
        sleep_requests = False
        if COMPONENT_SLEEP_MANAGER in components:
            answered = await self._async_probe_sleep_requests()
            if answered is None:
                return None
            sleep_requests = answered

        trouble_codes = False
        if COMPONENT_AUTOPID in components:
            answered = await self._async_probe_trouble_codes()
            if answered is None:
                return None
            trouble_codes = answered

        capabilities = DeviceCapabilities(
            api_level=API_LEVEL_V6,
            components=components,
            sleep_requests=sleep_requests,
            trouble_codes=trouble_codes,
        )
        _LOGGER.debug(
            "Capability probe of %s: V6 API with %d components%s%s",
            self._base,
            len(components),
            ", takes sleep requests" if sleep_requests else "",
            ", reads trouble codes" if trouble_codes else "",
        )
        return capabilities

    async def _async_probe_trouble_codes(self) -> bool | None:
        """Ask whether the firmware keeps a trouble code report (GET /api/autopid/dtc).

        True or False for a device that answered, None when it was lost
        between two probe requests. A 401 is raised, as everywhere in the
        probe. A firmware without the route answers 404.
        """
        try:
            answer = await self._request(
                "GET", API_DTC_PATH, request_timeout=API_PROBE_TIMEOUT,
            )
        except MeatPiApiConnectionError as err:
            _LOGGER.debug(
                "Capability probe of %s: device lost mid-probe (%s)",
                self._base,
                err,
            )
            return None
        except MeatPiApiAuthError:
            raise
        except MeatPiApiError as err:
            _LOGGER.debug(
                "Capability probe of %s: no trouble codes (%s)", self._base, err,
            )
            return False
        return isinstance(answer, dict) and isinstance(answer.get("report"), dict)

    async def _async_probe_sleep_requests(self) -> bool | None:
        """Ask whether the firmware takes sleep requests (GET /api/sleep).

        A firmware that does (6.0.0-beta.17) reports its keep-awake lease
        there. True or False for a device that answered, None when it was
        lost between two probe requests. A 401 is raised, as everywhere in
        the probe.
        """
        try:
            sleep = await self._request(
                "GET", API_SLEEP_PATH, request_timeout=API_PROBE_TIMEOUT,
            )
        except MeatPiApiConnectionError as err:
            _LOGGER.debug(
                "Capability probe of %s: device lost mid-probe (%s)",
                self._base,
                err,
            )
            return None
        except MeatPiApiAuthError:
            raise
        except MeatPiApiError as err:
            _LOGGER.debug(
                "Capability probe of %s: no sleep status (%s)", self._base, err,
            )
            return False
        return isinstance(sleep, dict) and SLEEP_REQUESTS_PROBE_KEY in sleep

    def _parse_components(self, settings: Any) -> frozenset[str]:
        """Extract the firmware component names from a /api/settings body.

        Bounds what a glitching device can put in the capability set: caps
        the count and skips absurd or non-string names.
        """
        raw_components = (
            settings.get("components") if isinstance(settings, dict) else None
        )
        if not isinstance(raw_components, list):
            return frozenset()
        names: set[str] = set()
        for component in raw_components:
            if len(names) >= MAX_API_COMPONENTS:
                _LOGGER.debug(
                    "Capability probe of %s: component list capped at %d entries",
                    self._base,
                    MAX_API_COMPONENTS,
                )
                break
            if not isinstance(component, dict):
                continue
            name = component.get("name")
            if (
                isinstance(name, str)
                and name
                and len(name) <= MAX_API_COMPONENT_NAME_LENGTH
            ):
                names.add(name)
        return frozenset(names)

    async def async_auth_required(self) -> bool | None:
        """Ask once whether the device wants its admin password.

        One ``GET /api/status`` without any secret, for the moment a device
        is added. True: it answered 401. False: it answered anything else.
        None: it did not answer (asleep, away, a wrong address).
        """
        try:
            await self._request_text(
                "GET", API_STATUS_PATH, request_timeout=AUTH_PREFLIGHT_TIMEOUT,
            )
        except MeatPiApiAuthError:
            return True
        except MeatPiApiConnectionError:
            return None
        except MeatPiApiError:
            return False
        return False

    async def async_create_token(self, password: str, name: str) -> str:
        """Exchange the admin password for an app token (POST /api/auth/token).

        The password goes to the device with this one request and is not
        kept. The device answers with the token once; the same ``name``
        again replaces that name's token. Raises MeatPiApiAuthError for a
        wrong password and MeatPiApiError with the status for every other
        refusal: 404 or 405 (a firmware before 6.0.0-beta.16), 409 (the
        admin password is off: no token is needed), 507 (all tokens of the
        device are in use).
        """
        text, _ = await self._request_text(
            "POST",
            API_AUTH_TOKEN_PATH,
            request_timeout=API_PROBE_TIMEOUT,
            secret=password,
            json_body={"name": name},
        )
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not 0 < len(token) <= AUTH_TOKEN_MAX_LENGTH:
            raise MeatPiApiError(
                f"Device API POST {API_AUTH_TOKEN_PATH}: no token in the answer",
            )
        return token

    async def async_revoke_token(self, name: str) -> None:
        """Give an app token back (DELETE /api/auth/token?name=...).

        The device takes this from the token of that name itself.
        """
        await self._request_text(
            "DELETE",
            API_AUTH_TOKEN_PATH,
            params={"name": name},
            request_timeout=API_PROBE_TIMEOUT,
        )

    async def async_restart(self) -> None:
        """Reboot the device (POST /api/restart)."""
        await self._request("POST", API_RESTART_PATH)

    async def async_keep_awake(self, seconds: int, *, poll: bool = True) -> None:
        """Keep the device awake for ``seconds`` (POST /api/sleep/keep_awake).

        A lease on the device: its sleep delay does not put it to sleep
        while the lease runs, a low battery still does. It ends by itself,
        and this call again replaces it. With ``poll`` the car stays polled
        while the lease runs: left to itself the device pauses its requests
        under the sleep voltage, and a device kept awake for its values
        would bring none. Without it the device is awake and that pause
        stays as its settings have it. Raises MeatPiApiError with the
        status for a refusal: 409 while the device is going to sleep, 404
        or 405 on a firmware before 6.0.0-beta.17.
        """
        await self._request_text(
            "POST",
            API_SLEEP_KEEP_AWAKE_PATH,
            request_timeout=API_PROBE_TIMEOUT,
            json_body={"seconds": seconds, "by": SLEEP_REQUEST_BY, "poll": poll},
        )

    async def async_keep_awake_end(self) -> None:
        """End the keep-awake lease now (DELETE /api/sleep/keep_awake)."""
        await self._request_text(
            "DELETE", API_SLEEP_KEEP_AWAKE_PATH, request_timeout=API_PROBE_TIMEOUT,
        )

    async def async_sleep(self, wake_after: int | None = None) -> None:
        """Put the device to sleep (POST /api/sleep/now).

        With ``wake_after`` (seconds, 10 to 7 days) it wakes after that
        time, or earlier when the battery voltage rises above its wake
        voltage; without one it wakes by that voltage only. Raises
        MeatPiApiError with the status and the device's reason in ``body``
        for a refusal: 409 without a wake time while the battery is not
        under the wake voltage, 409 while firmware is being written, 400
        for a wake time out of range, 404 or 405 on a firmware before
        6.0.0-beta.17.
        """
        body: dict[str, Any] = {"by": SLEEP_REQUEST_BY}
        if wake_after is not None:
            body["wake_after_s"] = wake_after
        await self._request_text(
            "POST",
            API_SLEEP_NOW_PATH,
            request_timeout=API_PROBE_TIMEOUT,
            json_body=body,
        )

    async def async_get_dtc(self) -> Any:
        """The device's trouble code report (GET /api/autopid/dtc), as decoded.

        dtc.parse_dtc_answer reads it; anything but a JSON object is no
        report. Raises as every request does.
        """
        return await self._request(
            "GET", API_DTC_PATH, request_timeout=API_PROBE_TIMEOUT,
        )

    async def async_start_dtc_scan(self) -> None:
        """Start a scan of the car's trouble codes (POST /api/autopid/dtc/scan).

        The scan only reads (OBD modes 03, 07 and 0A) and runs on the device
        after the answer (202); ``scanning`` in the report shows it. Raises
        MeatPiApiError with the status for a refusal: 403 while trouble
        codes are switched off on the device, 409 while another job runs on
        the car's bus. Clearing the codes is deliberately not offered.
        """
        await self._request_text(
            "POST", API_DTC_SCAN_PATH, request_timeout=API_PROBE_TIMEOUT,
        )

    async def async_sync_time(self) -> None:
        """Trigger an on-demand SNTP sync (POST /api/rtc/sync).

        The firmware blocks for up to ~32 s in the worst case, hence the
        generous request timeout.
        """
        await self._request("POST", API_RTC_SYNC_PATH)

    async def async_get_logger_status(self) -> dict[str, Any] | None:
        """Return the data-logger status (GET /api/logger), or None."""
        result = await self._request("GET", LOGGER_STATUS_PATH)
        return result if isinstance(result, dict) else None

    async def async_export_log_rows(
        self,
        since: str | None,
        limit: int,
    ) -> LogExportPage | None:
        """Fetch one page of logged rows via the cursor export route.

        ``since`` is the device's own cursor from a previous page
        (``<file-epoch>:<offset>``), a plain epoch (seconds or
        milliseconds: the rows from that moment on), or None for the
        oldest retained file. The firmware answers NDJSON: a ``_file``
        line ahead of each file's rows, the rows verbatim (``ts`` in epoch
        milliseconds, ``param`` as ``<source>.<name>``), then a FINAL
        ``_cursor`` line with ``more``; a CSV params stream answers
        ``ts_ms,param,value`` rows under one header per file. The old
        proposal shape (bare rows + an ``X-Next-Since`` header) is read
        too.

        Returns None when the firmware does not implement the export route
        (HTTP 404) so the caller can fall back to file downloads; a page
        flagged ``unsupported_format`` when the device's params stream is
        in a format the route cannot serve (HTTP 400).
        """
        params = {"stream": "params", "limit": str(limit)}
        if since:
            params["since"] = since
        try:
            text, headers = await self._request_text(
                "GET",
                LOGGER_EXPORT_PATH,
                params=params,
                max_bytes=HISTORY_EXPORT_PAGE_BYTES,
            )
        except MeatPiApiError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                return None
            if err.status == HTTPStatus.BAD_REQUEST:
                return LogExportPage(unsupported_format=True)
            raise

        page = LogExportPage()
        skipped = 0
        current_file: str | None = None  # the `_file` line ahead of a file's rows
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                try:
                    decoded = json.loads(stripped)
                except ValueError:
                    skipped += 1
                    continue
                if not isinstance(decoded, dict):
                    skipped += 1
                    continue
                if "_cursor" in decoded:
                    cursor = decoded["_cursor"]
                    page.cursor = cursor if isinstance(cursor, str) and cursor else None
                    page.more = bool(decoded.get("more"))
                    continue
                if "_file" in decoded:
                    if isinstance(decoded["_file"], str):
                        page.files.append(decoded["_file"])
                        current_file = decoded["_file"]
                    continue
                # the file a row came from rides along (the clock journal
                # re-bases rows per file, history.rebase_row)
                if current_file is not None and "_file" not in decoded:
                    decoded["_file"] = current_file
                page.rows.append(decoded)
                continue
            # csv: ts_ms,source.name,value (the header row is not numeric)
            fields = stripped.split(",", 2)
            if len(fields) == 3 and fields[0].strip().isdigit():
                row = {"ts": fields[0].strip(), "param": fields[1].strip(), "value": fields[2].strip()}
                if current_file is not None:
                    row["_file"] = current_file
                page.rows.append(row)
            else:
                skipped += 1
        if skipped:
            _LOGGER.debug(
                "Log export from %s: skipped %d undecodable line(s)",
                self._base,
                skipped,
            )

        if page.cursor is None:
            raw_cursor = headers.get("X-Next-Since")
            if raw_cursor is not None:
                try:
                    float(raw_cursor)
                except ValueError:
                    pass
                else:
                    page.cursor = raw_cursor
                    page.more = len(page.rows) >= limit
        return page

    async def async_get_clock_journal(self) -> list[dict[str, Any]]:
        """The device's clock journal (``/sd/logs/clock.jsonl``) as events.

        One JSON object per line: ``boot``, ``valid``, ``step`` (with
        ``ts_before``, ``ts_after``, ``delta_ms`` and the log files that
        were open) and ``rotate``. Empty when the device has no journal
        (no card, nothing happened yet, an older firmware): the rows are
        then taken as stamped.
        """
        try:
            text = await self.async_fs_download(
                CLOCK_JOURNAL_PATH, max_bytes=CLOCK_JOURNAL_MAX_BYTES,
            )
        except MeatPiApiError:
            return []
        events: list[dict[str, Any]] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                decoded = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(decoded, dict):
                events.append(decoded)
        return events

    async def async_download_gpx(
        self,
        since: str | None,
        *,
        limit: int,
        until: int | None = None,
    ) -> GpxPage | None:
        """Fetch the recorded GPS fix as a GPX document (GET /api/logger/gpx).

        ``since`` as for the export (the device's cursor or a plain epoch).
        The device closes the document with a comment naming where its
        scan stopped and whether more follows. Returns None when the
        firmware has no such route (HTTP 404); a page flagged
        ``unsupported_format`` on HTTP 400 (a sqlite or binary log).
        """
        params = {"limit": str(limit)}
        if since:
            params["since"] = since
        if until:
            params["until"] = str(int(until))
        try:
            text, _ = await self._request_text(
                "GET",
                LOGGER_GPX_PATH,
                params=params,
                request_timeout=90,
                max_bytes=GPX_PAGE_BYTES,
            )
        except MeatPiApiError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                return None
            if err.status == HTTPStatus.BAD_REQUEST:
                return GpxPage(unsupported_format=True)
            raise
        page = GpxPage(text=text, points=text.count("<trkpt "))
        match = _GPX_TRAILER.search(text)
        if match:
            page.cursor = match.group(1)
            page.more = match.group(2) == "true"
            page.points = int(match.group(3))
        return page

    async def async_fs_list(self, path: str) -> list[dict[str, Any]]:
        """List a device directory (GET /api/fs/list)."""
        result = await self._request_text(
            "GET", FS_LIST_PATH, params={"path": path},
        )
        try:
            listing = json.loads(result[0])
        except ValueError:
            return []
        entries = listing.get("entries") if isinstance(listing, dict) else None
        if not isinstance(entries, list):
            return []
        return [entry for entry in entries if isinstance(entry, dict)]

    async def async_fs_download(self, path: str, *, max_bytes: int) -> str:
        """Download a device file as text (GET /api/fs/download), bounded."""
        text, _ = await self._request_text(
            "GET", FS_DOWNLOAD_PATH, params={"path": path}, max_bytes=max_bytes,
        )
        return text
