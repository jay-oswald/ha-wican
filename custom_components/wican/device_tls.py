"""The device's own certificate: learned once, the only one accepted after.

Firmware 6.0.0-beta.18 answers on port 443 as well, with a certificate the
device made itself. No authority signed it, so the usual check of a
certificate cannot pass. Home Assistant does what the owner of a browser
does by hand: at the first contact it reads the SHA-256 of the certificate
and keeps it in the entry (``CONF_TLS_FINGERPRINT``). From then on every
request to that device goes to its https address and is made only when the
certificate of the connection has that SHA-256. The app token, the admin
password of the password steps and a firmware file then travel encrypted,
and a device that sends plain http on to https ("Plain http from the home
network" on "Redirected") keeps working.

What this does not give: the first contact trusts whoever answers (trust on
first use). Somebody who sits between Home Assistant and the device at that
moment is kept as the device. The fingerprint is in the diagnostics and on
the device's own page (All Settings > Web server) to compare.

An entry without a kept fingerprint speaks plain http exactly as before: a
device with older firmware, or one whose encrypted connection is off.

A kept fingerprint is never dropped silently. A device that shows another
certificate (a factory reset makes a new one), or that says its encrypted
connection is off, is not asked anything more until the user has decided
(``helpers.note_device_certificate_changed``, the config flow's
``certificate`` steps).
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
import json
import logging
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, Fingerprint
from yarl import URL

from .const import (
    API_AUTH_STATE_PATH,
    CONF_TLS_FINGERPRINT,
    DEVICE_HTTPS_PORT,
    TLS_FINGERPRINT_BYTES,
    TLS_STATE_MAX_BYTES,
    TLS_STATE_TIMEOUT,
)
from .helpers import async_read_capped

if TYPE_CHECKING:
    from aiohttp import ClientSession
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


def parse_fingerprint(value: object) -> bytes | None:
    """The bytes of a SHA-256 written in hex, with or without colons.

    None for anything else: a fingerprint that cannot be read is no
    fingerprint, and the entry then speaks plain http.
    """
    if not isinstance(value, str):
        return None
    text = value.replace(":", "")
    if len(text) != 2 * TLS_FINGERPRINT_BYTES:
        return None
    try:
        return bytes.fromhex(text)
    except ValueError:
        return None


def format_fingerprint(digest: bytes) -> str:
    """A fingerprint the way the device's page and a browser show it."""
    return digest.hex(":").upper()


def secure_url(url: str | URL) -> URL:
    """The https address of a device address: its host, port 443, its path."""
    plain = URL(url)
    return URL.build(
        scheme="https",
        host=plain.host or "",
        port=DEVICE_HTTPS_PORT,
        path=plain.path,
        query_string=plain.query_string,
    )


def entry_fingerprint(entry: ConfigEntry[Any]) -> bytes | None:
    """The certificate this entry holds for its device, None for none."""
    return parse_fingerprint(entry.data.get(CONF_TLS_FINGERPRINT))


def device_request(
    entry: ConfigEntry[Any], url: str | URL,
) -> tuple[str, dict[str, Any]]:
    """Where a request to this entry's device goes, and what it must check.

    For every request that does not go through MeatPiApiClient: the
    webhook registration, the release of a removed entry's webhook, a
    firmware upload. An entry without a certificate gets its address back
    and no argument: the device is asked as it always was. An entry with
    one gets the https address and the ``ssl`` argument that accepts that
    certificate only.
    """
    fingerprint = entry_fingerprint(entry)
    if fingerprint is None:
        return str(url), {}
    return str(secure_url(url)), {"ssl": Fingerprint(fingerprint)}


def _named_fingerprint(state: object) -> bytes | None:
    """The fingerprint an answer of GET /api/auth/state names."""
    https = state.get("https") if isinstance(state, dict) else None
    return parse_fingerprint(https.get("fingerprint")) if isinstance(https, dict) else None


async def _async_auth_state(
    session: ClientSession, url: URL, **request: Any,
) -> object:
    """One GET /api/auth/state: the decoded answer, None for no usable one.

    Never follows a redirect: the question is what this address says.
    """
    try:
        async with asyncio.timeout(TLS_STATE_TIMEOUT):
            response = await session.get(url, allow_redirects=False, **request)
            raw = await async_read_capped(response, TLS_STATE_MAX_BYTES)
    except (TimeoutError, ClientError, ValueError) as err:
        _LOGGER.debug("No answer about the certificate from %s: %r", url, err)
        return None
    if response.status != HTTPStatus.OK or raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


async def async_read_certificate(session: ClientSession, base_url: str) -> bytes | None:
    """The SHA-256 of the certificate a device shows on its https port.

    None for a device without https (older firmware, the setting off), for
    one that does not answer and for an answer that is not a device's.

    Two requests. The first accepts any certificate and reads the
    fingerprint the device names (no password is needed for it, and none
    is sent). The second is made under that fingerprint: it only gets an
    answer when the certificate of the connection is the named one, so
    what is kept afterwards is a fingerprint that works.
    """
    url = secure_url(base_url).with_path(API_AUTH_STATE_PATH)
    named = _named_fingerprint(await _async_auth_state(session, url, ssl=False))
    if named is None:
        return None
    confirmed = await _async_auth_state(session, url, ssl=Fingerprint(named))
    if _named_fingerprint(confirmed) != named:
        _LOGGER.debug(
            "The device at %s names a certificate it does not show", url.host,
        )
        return None
    return named


async def async_says_https_off(session: ClientSession, base_url: str) -> bool:
    """Whether a device says in clear that it has no encrypted connection.

    Asked of a device whose kept certificate no longer answers. True only
    for an answer that is a device's own: the object of GET /api/auth/state
    (it has ``password_set``) that does not say the https server runs (the
    setting was switched off). No answer, a redirect to https and any
    other answer are False: a device that is asleep is not one without
    https, and neither is another machine that took the address. A
    firmware before 6.0.0-beta.18 has no such route: a device taken back
    to one is removed and added again.
    """
    url = URL(base_url).with_path(API_AUTH_STATE_PATH)
    state = await _async_auth_state(session, url)
    if not isinstance(state, dict) or "password_set" not in state:
        return False
    https = state.get("https")
    return not (isinstance(https, dict) and https.get("running") is True)
