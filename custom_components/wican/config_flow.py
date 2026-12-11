"""Config flow for the MeatPi integration."""

from __future__ import annotations

from http import HTTPStatus
import logging
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant import config_entries
from homeassistant.components import onboarding
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_TOKEN, CONF_WEBHOOK_ID
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType
import voluptuous as vol
from yarl import URL

from .api import MeatPiApiClient
from .const import (
    CONF_DEVICE_TYPE,
    CONF_HISTORY_PREFER_LIVE,
    CONF_HISTORY_STATES,
    CONF_HISTORY_STATES_STEP,
    CONF_HISTORY_SYNC,
    CONF_KEEP_LAST_VALUES,
    CONF_POST_INTERVAL,
    CONF_RELEASE_DEFINITIONS,
    CONF_TLS_FINGERPRINT,
    DEFAULT_HISTORY_PREFER_LIVE,
    DEFAULT_HISTORY_STATES,
    DEFAULT_HISTORY_STATES_STEP,
    DEFAULT_HISTORY_SYNC,
    DEFAULT_KEEP_LAST_VALUES,
    DEFAULT_POST_INTERVAL,
    DEFAULT_RELEASE_DEFINITIONS,
    DOMAIN,
    MAX_HISTORY_STATES_STEP,
    MAX_POST_INTERVAL,
    MIN_HISTORY_STATES_STEP,
    MIN_POST_INTERVAL,
    REAUTH_CERTIFICATE,
)
from .device_tls import (
    async_read_certificate,
    async_says_https_off,
    format_fingerprint,
    parse_fingerprint,
)
from .devices import DEVICE_TYPE_GENERIC, is_known_device_type
from .exceptions import (
    MeatPiApiAuthError,
    MeatPiApiCertificateError,
    MeatPiApiConnectionError,
    MeatPiApiError,
)
from .helpers import async_device_token_name, resolve_webhook_url
from .removed_webhooks import async_get_removed_webhooks

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from ipaddress import IPv4Address, IPv6Address

    from homeassistant.config_entries import ConfigFlowResult
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

_LOGGER = logging.getLogger(__name__)


def _address_tokens(*values: Any) -> set[str]:
    """Reduce address strings (URLs, hostnames, IPs) to comparable hosts.

    "http://wican_1.local:80", "wican_1.local." and "WICAN_1.LOCAL" all
    reduce to "wican_1.local", so the same physical device is recognized
    across the manual flow (URL-keyed) and zeroconf (MAC-keyed).
    """
    tokens: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        candidate = value.strip().lower().rstrip(".")
        if not candidate:
            continue
        try:
            url = URL(candidate if "://" in candidate else f"http://{candidate}")
            host = url.host
        except ValueError:
            host = None
        tokens.add(host.rstrip(".") if host else candidate)
    return tokens


# The one field of the password steps. The password is used for one request
# to the device (it is exchanged for an app token) and is never stored.
PASSWORD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password",
            ),
        ),
    },
)


# Why a device that answered gave no app token: its status, the form's message.
_TOKEN_REFUSALS: dict[int, str] = {
    HTTPStatus.NOT_FOUND: "firmware_too_old",  # no such route before 6.0.0-beta.16
    HTTPStatus.METHOD_NOT_ALLOWED: "firmware_too_old",
    HTTPStatus.INSUFFICIENT_STORAGE: "tokens_full",  # all eight in use
}


def _device_base_urls(data: Mapping[str, Any]) -> list[str]:
    """The addresses a device is asked at from a flow, most local first.

    The addresses the entry stores for the device (the ones its webhook
    is released at when the entry is removed): its host, its mDNS name and
    its VPN tunnel address. Not the source address of its last push, which
    behind a proxy or a NAT is not the device.
    """
    urls: list[str] = []
    for key in (CONF_HOST, "mdns", "vpn_ip"):
        value = data.get(key)
        url = _format_http_url(value, None) if isinstance(value, str) else None
        if url and url not in urls:
            urls.append(url)
    return urls


async def _async_learn_certificate(
    hass: HomeAssistant, base_urls: Iterable[str],
) -> bytes | None:
    """The certificate a device shows on its https port (its SHA-256).

    Asked before anything else of a device that is being added, and before
    a password is typed: what follows then travels encrypted, to that
    certificate only (device_tls.py). None for a device without https
    (older firmware, the setting off), for one that does not answer and on
    anything unexpected: the device is then spoken to in clear, as before.
    """
    session = async_get_clientsession(hass)
    for base in base_urls:
        try:
            digest = await async_read_certificate(session, base)
        except Exception:  # this question never fails a flow
            _LOGGER.debug("No certificate learned from %s", base, exc_info=True)
            continue
        if digest is not None:
            return digest
    return None


async def _async_shown_certificate(
    hass: HomeAssistant, base_urls: list[str],
) -> tuple[bytes | None, bool]:
    """What a device whose kept certificate no longer answers shows now.

    ``(its SHA-256, True)`` when it shows a certificate, ``(None, True)``
    when it says in clear that its encrypted connection is off, and
    ``(None, False)`` when it does not answer at all.
    """
    digest = await _async_learn_certificate(hass, base_urls)
    if digest is not None:
        return digest, True
    session = async_get_clientsession(hass)
    for base in base_urls:
        try:
            if await async_says_https_off(session, base):
                return None, True
        except Exception:  # this question never fails a flow
            _LOGGER.debug("No answer in clear from %s", base, exc_info=True)
    return None, False


async def _async_device_wants_password(
    hass: HomeAssistant,
    base_urls: Iterable[str],
    fingerprint: bytes | None = None,
) -> bool:
    """One question while a device is added: does it ask for its admin password?

    False when it does not, when it does not answer (asleep, away) and on
    anything unexpected: the device is then added as it always was, and a
    password it wants after all is asked for by the reauthentication flow.
    ``fingerprint`` is the certificate learned for the device: with it the
    question goes over https.
    """
    session = async_get_clientsession(hass)
    for base in base_urls:
        try:
            wanted = await MeatPiApiClient(
                session, base, fingerprint=fingerprint,
            ).async_auth_required()
        except Exception:  # adding a device never fails on this question
            _LOGGER.debug("No answer about a password from %s", base, exc_info=True)
            continue
        if wanted is not None:
            return wanted
    return False


async def _async_exchange_password(
    hass: HomeAssistant,
    base_urls: Iterable[str],
    password: str,
    fingerprint: bytes | None = None,
) -> tuple[str | None, str | None]:
    """Exchange a device's admin password for an app token: (token, error).

    ``error`` is the key of the message for the form, None when the step is
    done. A token of None with no error: the device says its admin password
    is off, so it needs no token. The password goes to the device in this
    one request and is neither stored nor logged. ``fingerprint`` is the
    certificate kept or learned for the device: with it the password
    travels over https, to that certificate only, and a device that shows
    another one does not get it (the error ``certificate_changed``).
    """
    session = async_get_clientsession(hass)
    name = await async_device_token_name(hass)
    for base in base_urls:
        try:
            token = await MeatPiApiClient(
                session, base, fingerprint=fingerprint,
            ).async_create_token(password, name)
        except MeatPiApiConnectionError:
            continue  # another address of the device may answer
        except MeatPiApiCertificateError:
            return None, "certificate_changed"
        except MeatPiApiAuthError:
            return None, "invalid_auth"
        except MeatPiApiError as err:
            if err.status == HTTPStatus.CONFLICT:
                return None, None  # the admin password is off
            _LOGGER.debug("The device at %s gave no app token: %s", base, err)
            return None, _TOKEN_REFUSALS.get(err.status or 0, "unknown")
        return token, None
    return None, "cannot_connect"


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for MeatPi device discovery via Zeroconf."""

    VERSION = 1
    MINOR_VERSION = 3

    def __init__(self) -> None:
        """Initialize the config flow."""
        self.discovered_mdns: str | None = None
        self.discovered_host: str | None = None
        self.discovered_name: str | None = None
        self.discovered_unique_id: str | None = None
        self.discovered_device_type: str | None = None
        # An entry that waits for the device's admin password (step auth).
        self._pending_title = "MeatPi device"
        self._pending_data: dict[str, Any] = {}
        # The certificate a device showed in the step that asks about it:
        # the one that is kept when the user confirms.
        self._shown_certificate: bytes | None = None

    def _entry_matching_address(
        self, tokens: set[str],
    ) -> config_entries.ConfigEntry | None:
        """Find an existing entry that reaches one of these addresses.

        Manual entries are keyed by connection URL while zeroconf entries
        are keyed by MAC, so unique_id comparison alone cannot see that
        both describe the same physical device (M4).
        """
        if not tokens:
            return None
        for entry in self._async_current_entries(include_ignore=False):
            known = _address_tokens(
                entry.data.get("mdns"),
                entry.data.get("host"),
                entry.data.get("ip"),
                entry.unique_id,
            )
            if tokens & known:
                return entry
        return None

    def _entry_matching_device_id(
        self, device_id: str,
    ) -> config_entries.ConfigEntry | None:
        """Find an existing entry that already learned this device_id from pushes."""
        if not device_id:
            return None
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get("device_id") == device_id:
                return entry
        return None

    def _adopt_matching_entry(
        self,
        tokens: set[str],
        unique_id: str,
        connection_updates: dict[str, str],
        *,
        device_id: str = "",
    ) -> bool:
        """Upgrade a matching entry (by address or device_id) to this discovery's unique_id.

        Returns True when an existing entry adopted the discovery (the
        flow should abort as already configured).
        """
        matching = self._entry_matching_address(tokens) or self._entry_matching_device_id(
            device_id,
        )
        if matching is None:
            return False
        self.hass.config_entries.async_update_entry(
            matching,
            unique_id=unique_id,
            data={**matching.data, **connection_updates},
        )
        self.hass.config_entries.async_schedule_reload(matching.entry_id)
        return True

    def _refresh_configured_entry(self, connection_updates: dict[str, str]) -> None:
        """Refresh an already configured entry's address from a discovery.

        ``_abort_if_unique_id_configured(updates=...)`` would also do this,
        but its built-in reload is not allowed for entries that keep an
        update listener (ours re-registers the webhook when options
        change), so the reload is scheduled here.
        """
        if self.unique_id is None or not connection_updates:
            return
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            self.handler, self.unique_id,
        )
        if entry is None:
            return
        if (
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, **connection_updates},
            )
            and entry.state is config_entries.ConfigEntryState.LOADED
        ):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle manual setup initiated by the user."""
        if user_input is not None:
            mdns = user_input.get("mdns")
            host = user_input.get(CONF_HOST)
            title = host or mdns or "MeatPi device"

            # Prevent duplicate manual setups of the same device. A manually
            # entered device has no MAC/device_id yet, so key off the normalized
            # connection address the user provided.
            manual_unique_id = _format_http_url(mdns or host, None) or (mdns or host)
            if manual_unique_id:
                await self.async_set_unique_id(manual_unique_id)
                self._abort_if_unique_id_configured()

            # The same device may already exist under a MAC-keyed unique_id
            # (zeroconf discovery): match by connection address so a manual
            # re-add cannot create a duplicate entry with its own webhook.
            if self._entry_matching_address(_address_tokens(mdns, host)):
                return self.async_abort(reason="already_configured")

            webhook_id = uuid4().hex
            try:
                webhook_url = resolve_webhook_url(
                    self.hass,
                    webhook_id,
                    require_current_request=True,
                )
            except NoURLAvailableError:
                # This instance has no address at all a device could push
                # to (no network address yet and no URL configured). A
                # web server with SSL on does not end here: the resolver
                # hands out its https address. A friendly abort beats
                # "Unknown error occurred".
                return self.async_abort(reason="no_url_available")
            entry_data = {
                CONF_WEBHOOK_ID: webhook_id,
                "webhook_url": webhook_url,
            }
            if mdns:
                entry_data["mdns"] = _format_http_url(mdns, None) or mdns
            if host:
                entry_data["host"] = _format_http_url(host, None) or host

            return await self._async_create_or_ask_password(title, entry_data)

        data_schema = vol.Schema(
            {
                vol.Required("mdns"): str,
                vol.Optional(CONF_HOST): str,
            },
        )
        return self.async_show_form(step_id="user", data_schema=data_schema)

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Handle zeroconf discovery."""
        name = discovery_info.name or ""
        properties = discovery_info.properties or {}
        host = discovery_info.host
        host_ip = _string_ip(discovery_info.ip_address)
        # Zeroconf gives the host name as a fully qualified one, with a
        # trailing dot ("wican_<id>.local."); the device reports its own
        # address without it. Stored with the dot, every push changed the
        # address back and every start of Home Assistant changed it again:
        # a reload and two more registrations per start, and a dot at the
        # end of the entry's title.
        hostname = (getattr(discovery_info, "hostname", "") or "").rstrip(".")
        port = discovery_info.port

        if not host and not host_ip:
            return self.async_abort(reason="no_host")

        # Contract v2: only the dedicated MeatPi service types are
        # accepted (_wican._tcp / _meatpi._tcp). The legacy _http._tcp
        # instance-name/hostname matching is gone — firmware below the
        # supported minimum must be updated (a manual add still works and
        # surfaces the firmware-update repair issue).
        service_type = (getattr(discovery_info, "type", "") or "").lower()
        if not service_type.startswith(("_wican.", "_meatpi.")):
            _LOGGER.debug(
                "Ignoring zeroconf service not matching a MeatPi device: name=%s hostname=%s type=%s",
                name, hostname, service_type,
            )
            return self.async_abort(reason="not_wican")

        # Extract MAC address and device_id from TXT records (from firmware)
        mac_address = properties.get("mac", b"").decode("utf-8") if isinstance(properties.get("mac"), bytes) else properties.get("mac", "")
        device_id = properties.get("device_id", b"").decode("utf-8") if isinstance(properties.get("device_id"), bytes) else properties.get("device_id", "")

        # Device type from TXT records (newer firmware). Built-in and
        # catalog-defined slugs are accepted; an unknown slug on a MeatPi
        # service maps to the generic profile; legacy advertisements leave
        # it unset and setup infers it from the reported hw_version.
        raw_device_type = properties.get("device_type", "")
        if isinstance(raw_device_type, bytes):
            raw_device_type = raw_device_type.decode("utf-8", errors="replace")
        if is_known_device_type(raw_device_type):
            device_type: str | None = raw_device_type
        elif service_type.startswith("_meatpi."):
            device_type = DEVICE_TYPE_GENERIC
        else:
            device_type = None

        # Use MAC address as unique_id (most stable), fallback to device_id, then hostname
        if mac_address:
            # Normalize MAC address format (remove colons for unique_id)
            unique_id = mac_address.replace(":", "").lower()
            _LOGGER.debug("Using MAC address as unique_id: %s", unique_id)
        elif device_id:
            unique_id = device_id
            _LOGGER.debug("Using device_id as unique_id: %s", unique_id)
        else:
            # Fallback for older firmware without MAC/device_id
            base_id = hostname if hostname else name
            unique_id = f"{base_id}-{host}:{port}"
            _LOGGER.debug("Using hostname-based unique_id: %s", unique_id)

        # Store mdns/host for setup to attempt webhook registration later
        mdns_target = hostname or host
        mdns_url = _format_http_url(mdns_target, port)
        host_url = _format_http_url(host_ip or host, port)

        await self.async_set_unique_id(unique_id)
        # If already configured, refresh the stored connection info from this
        # discovery so IP/hostname changes propagate (discovery-update-info).
        connection_updates = {
            k: v
            for k, v in {"mdns": mdns_url, CONF_HOST: host_url}.items()
            if v
        }
        self._refresh_configured_entry(connection_updates)
        self._abort_if_unique_id_configured()

        # The device may already exist as a manual entry keyed by its
        # connection URL rather than this MAC: adopt the stable MAC-based
        # unique_id on that entry instead of creating a duplicate.
        if self._adopt_matching_entry(
            _address_tokens(hostname, host, host_ip),
            unique_id,
            connection_updates,
            device_id=device_id,
        ):
            return self.async_abort(reason="already_configured")

        _LOGGER.info("MeatPi device discovered via Zeroconf: name=%s hostname=%s url=%s", name, hostname, mdns_url)

        # Store discovery info for confirmation step
        self.discovered_mdns = mdns_url
        self.discovered_host = host_url
        self.discovered_name = hostname or name
        self.discovered_unique_id = unique_id
        self.discovered_mac = mac_address
        self.discovered_device_id = device_id
        self.discovered_device_type = device_type
        # A device discovered while it still posts to an entry removed here
        # is answered 410 Gone. With no entry left nothing else loads the
        # removed webhooks after a restart of Home Assistant.
        await async_get_removed_webhooks(self.hass)

        # The card on the integrations page: without a name every discovered
        # device stood there under the integration's name alone, and two
        # devices could only be told apart by opening each.
        self.context["title_placeholders"] = {
            "name": self.discovered_name or "MeatPi device",
        }

        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle user confirmation of discovered WiCAN device."""
        # Auto-add during onboarding for seamless setup
        if user_input is not None or not onboarding.async_is_onboarded(self.hass):
            webhook_id = uuid4().hex
            try:
                webhook_url = resolve_webhook_url(
                    self.hass,
                    webhook_id,
                    require_current_request=True,
                )
            except NoURLAvailableError:
                return self.async_abort(reason="no_url_available")

            return await self._async_create_or_ask_password(
                self.discovered_name or "MeatPi device",
                {
                    k: v
                    for k, v in {
                        "mdns": self.discovered_mdns,
                        CONF_HOST: self.discovered_host,
                        CONF_WEBHOOK_ID: webhook_id,
                        "webhook_url": webhook_url,
                        "mac": self.discovered_mac,
                        "device_id": self.discovered_device_id,
                        CONF_DEVICE_TYPE: self.discovered_device_type,
                    }.items()
                    if v
                },
                # Nobody is there to type a password during onboarding:
                # the reauthentication flow asks for it afterwards.
                may_ask=onboarding.async_is_onboarded(self.hass),
            )

        # Show confirmation dialog for established systems
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "name": self.discovered_name or "MeatPi device",
                "url": self.discovered_mdns or self.discovered_host or "Unknown",
            },
        )

    def _async_create_device_entry(
        self, title: str, data: dict[str, Any],
    ) -> ConfigFlowResult:
        """Create the entry of a device and show its webhook address."""
        return self.async_create_entry(
            title=title,
            data=data,
            description_placeholders={
                "webhook_url": data["webhook_url"],
                "docs_url": "https://github.com/meatpiHQ/wican-fw",
            },
        )

    async def _async_create_or_ask_password(
        self, title: str, data: dict[str, Any], *, may_ask: bool = True,
    ) -> ConfigFlowResult:
        """Create the entry, after the password step for a device that asks.

        A device with its admin password on refuses every request Home
        Assistant makes (the webhook registration first of all), so the
        password is asked for before the entry exists. One request finds
        out; a device that does not answer is added as it always was.

        Before that the device's certificate is learned, when it has one
        (firmware 6.0.0-beta.18): its fingerprint goes into the entry, and
        everything from the password question on travels over https.
        """
        urls = _device_base_urls(data)
        fingerprint = await _async_learn_certificate(self.hass, urls)
        if fingerprint is not None:
            data = {**data, CONF_TLS_FINGERPRINT: fingerprint.hex()}
        if may_ask and await _async_device_wants_password(
            self.hass, urls, fingerprint,
        ):
            self._pending_title = title
            self._pending_data = data
            return await self.async_step_auth()
        return self._async_create_device_entry(title, data)

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Ask for the admin password of a device that is being added."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token, error = await _async_exchange_password(
                self.hass,
                _device_base_urls(self._pending_data),
                user_input[CONF_PASSWORD],
                parse_fingerprint(self._pending_data.get(CONF_TLS_FINGERPRINT)),
            )
            if error is None:
                data = dict(self._pending_data)
                if token is not None:
                    data[CONF_TOKEN] = token
                return self._async_create_device_entry(self._pending_title, data)
            errors["base"] = error
        return self.async_show_form(
            step_id="auth",
            data_schema=PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"name": self._pending_title},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """The device asks for something only the user can give.

        Its admin password (it answered 401), or a word on its certificate:
        it shows another one than the kept one, or says its encrypted
        connection is off (helpers.note_device_certificate_changed starts
        the flow with REAUTH_CERTIFICATE in its data).
        """
        if entry_data.get(REAUTH_CERTIFICATE):
            return await self.async_step_certificate()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Exchange the admin password for an app token and keep the token."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            urls = _device_base_urls(entry.data)
            # Over https when the device has it: to the kept certificate,
            # or to the one learned here for an entry that has none yet.
            fingerprint = parse_fingerprint(entry.data.get(CONF_TLS_FINGERPRINT))
            learned = (
                await _async_learn_certificate(self.hass, urls)
                if fingerprint is None
                else None
            )
            token, error = await _async_exchange_password(
                self.hass, urls, user_input[CONF_PASSWORD], fingerprint or learned,
            )
            if error == "certificate_changed":
                # Not a matter of the password: the device is not the one
                # this entry knows. The password was not sent.
                return await self.async_step_certificate()
            if error is None:
                # A device whose password is off needs no token: a stored
                # one is dropped with it.
                data = {k: v for k, v in entry.data.items() if k != CONF_TOKEN}
                if token is not None:
                    data[CONF_TOKEN] = token
                if learned is not None:
                    data[CONF_TLS_FINGERPRINT] = learned.hex()
                # Scheduled explicitly: async_update_reload_and_abort is not
                # allowed for entries that keep an update listener.
                self.hass.config_entries.async_update_entry(entry, data=data)
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    async def async_step_certificate(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """The device shows another certificate than the kept one: confirm it.

        A factory reset of the device makes a new certificate, and so does
        somebody between Home Assistant and the device. Both fingerprints
        are shown; the new one is on the device's own page to compare. The
        one that is kept on Submit is the one that was shown, not whatever
        the device shows at that moment. Nothing was sent to the device
        meanwhile, and nothing is until this is confirmed.
        """
        entry = self._get_reauth_entry()
        kept = parse_fingerprint(entry.data.get(CONF_TLS_FINGERPRINT))
        if user_input is not None and self._shown_certificate is not None:
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_TLS_FINGERPRINT: self._shown_certificate.hex(),
                },
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="certificate_accepted")

        shown, answered = await _async_shown_certificate(
            self.hass, _device_base_urls(entry.data),
        )
        if not answered:
            return self.async_abort(reason="certificate_no_answer")
        if shown is None:
            return await self.async_step_certificate_off()
        if shown == kept:
            # The kept certificate answers again: nothing to decide.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="certificate_unchanged")
        self._shown_certificate = shown
        return self.async_show_form(
            step_id="certificate",
            description_placeholders={
                "name": entry.title,
                "kept": format_fingerprint(kept) if kept else "-",
                "shown": format_fingerprint(shown),
            },
        )

    async def async_step_certificate_off(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """The device says its encrypted connection is off: confirm plain http.

        On Submit the kept certificate is dropped and the device is spoken
        to in clear again, the app token included. Until then nothing is
        sent to it.
        """
        entry = self._get_reauth_entry()
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    k: v for k, v in entry.data.items() if k != CONF_TLS_FINGERPRINT
                },
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="certificate_dropped")
        kept = parse_fingerprint(entry.data.get(CONF_TLS_FINGERPRINT))
        return self.async_show_form(
            step_id="certificate_off",
            description_placeholders={
                "name": entry.title,
                "kept": format_fingerprint(kept) if kept else "-",
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle reconfiguration of an existing entry (host/mDNS)."""
        reconfigure_entry = self._get_reconfigure_entry()

        if user_input is not None:
            data = dict(reconfigure_entry.data)
            mdns = user_input.get("mdns")
            host = user_input.get(CONF_HOST)
            if mdns:
                data["mdns"] = _format_http_url(mdns, None) or mdns
            if host:
                data["host"] = _format_http_url(host, None) or host
            # Scheduled explicitly: async_update_reload_and_abort is not
            # allowed for entries that keep an update listener (ours
            # re-registers the webhook when options change).
            self.hass.config_entries.async_update_entry(
                reconfigure_entry, data=data,
            )
            self.hass.config_entries.async_schedule_reload(
                reconfigure_entry.entry_id,
            )
            return self.async_abort(reason="reconfigure_successful")

        current = reconfigure_entry.data
        data_schema = vol.Schema(
            {
                vol.Required(
                    "mdns", default=current.get("mdns", ""),
                ): str,
                vol.Optional(
                    CONF_HOST, default=current.get("host", ""),
                ): str,
            },
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=data_schema,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> MeatPiOptionsFlow:
        return MeatPiOptionsFlow(config_entry)


class MeatPiOptionsFlow(config_entries.OptionsFlow):
    """Options flow to configure WiCAN settings."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._initial_options = dict(config_entry.options)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        options = dict(self.config_entry.options) if self.hass is not None else self._initial_options
        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_POST_INTERVAL,
                    default=options.get(CONF_POST_INTERVAL, DEFAULT_POST_INTERVAL),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_POST_INTERVAL, max=MAX_POST_INTERVAL),
                ),
                vol.Required(
                    CONF_HISTORY_SYNC,
                    default=options.get(CONF_HISTORY_SYNC, DEFAULT_HISTORY_SYNC),
                ): bool,
                vol.Required(
                    CONF_HISTORY_PREFER_LIVE,
                    default=options.get(
                        CONF_HISTORY_PREFER_LIVE, DEFAULT_HISTORY_PREFER_LIVE,
                    ),
                ): bool,
                vol.Required(
                    CONF_HISTORY_STATES,
                    default=options.get(CONF_HISTORY_STATES, DEFAULT_HISTORY_STATES),
                ): bool,
                vol.Required(
                    CONF_HISTORY_STATES_STEP,
                    default=options.get(
                        CONF_HISTORY_STATES_STEP, DEFAULT_HISTORY_STATES_STEP,
                    ),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(
                        min=MIN_HISTORY_STATES_STEP, max=MAX_HISTORY_STATES_STEP,
                    ),
                ),
                vol.Required(
                    CONF_KEEP_LAST_VALUES,
                    default=options.get(
                        CONF_KEEP_LAST_VALUES, DEFAULT_KEEP_LAST_VALUES,
                    ),
                ): bool,
                vol.Required(
                    CONF_RELEASE_DEFINITIONS,
                    default=options.get(
                        CONF_RELEASE_DEFINITIONS, DEFAULT_RELEASE_DEFINITIONS,
                    ),
                ): bool,
            },
        )
        return self.async_show_form(step_id="init", data_schema=data_schema)


def _format_http_url(address: str | None, port: int | None) -> str | None:
    """Normalize an address into an http URL."""
    if not address:
        return None

    address = address.strip()
    if not address:
        return None

    if address.startswith(("http://", "https://")):
        return address

    try:
        return str(
            URL.build(
                scheme="http",
                host=address.strip("[]"),
                port=port,
            ),
        )
    except ValueError:
        return None


def _string_ip(ip: IPv4Address | IPv6Address | None) -> str | None:
    """Return the string form of an ipaddress object."""
    if ip is None:
        return None
    return str(ip)
