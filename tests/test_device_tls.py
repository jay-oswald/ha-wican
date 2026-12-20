"""A device with its encrypted connection (firmware 6.0.0-beta.18).

The firmware answers on port 443 as well, with a certificate the device
made itself, and it can send plain http from the home network on to https
("Plain http from the home network": "Redirected"). Until then the
integration spoke plain http only: the app token, the admin password of the
password step and a firmware file travelled in clear, and a device on
"Redirected" answered every request with a 307 that nothing understood.

The integration keeps the certificate's SHA-256 at the first contact (trust
on first use) and from then on speaks https to the device, to that
certificate only (device_tls.py). A device that shows another certificate,
or that says its encrypted connection is off, gets nothing more until the
user has decided (the ``certificate`` steps of the config flow).

Everything here runs through the device simulator (its encrypted
connection: a request to its https address is judged by its ``ssl``
argument as a real connection is), the integration's real client, its real
probe, its real registration and its real questions about a certificate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from aiohttp import Fingerprint, ServerFingerprintMismatch
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_TOKEN
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import pytest
from yarl import URL

from custom_components.wican import (
    _async_register_webhook_on_device,
    _async_request_capability_probe,
    _probe_met_another_certificate,
    _schedule_history_sync,
)
from custom_components.wican.api import LEGACY_CAPABILITIES, MeatPiApiClient
from custom_components.wican.config_flow import (
    _async_learn_certificate as _flow_learn_certificate,
    _async_shown_certificate,
)
from custom_components.wican.const import (
    CONF_TLS_FINGERPRINT,
    DOMAIN,
    HISTORY_TRIGGER_PUSH,
)
from custom_components.wican.device_tls import (
    async_read_certificate,
    async_says_https_off,
    device_request,
    entry_fingerprint,
    format_fingerprint,
    parse_fingerprint,
    secure_url,
)
from custom_components.wican.diagnostics import async_get_config_entry_diagnostics
from custom_components.wican.exceptions import (
    MeatPiApiCertificateError,
    MeatPiApiConnectionError,
    MeatPiApiError,
    MeatPiApiHttpsRequiredError,
)
from custom_components.wican.helpers import async_device_token_name
from custom_components.wican.history import async_sync_history
from custom_components.wican.update import MeatPiUpdateEntity
from tests.conftest import MockConfigEntry
from tests.device_sim import MeatPiDeviceSimulator, SimulatedDeviceApi

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# The real registration, and in the flows the real questions (does the
# device want a password, which certificate does it show).
pytestmark = [
    pytest.mark.real_webhook_registration,
    pytest.mark.real_auth_preflight,
]

BASE_URL = "http://wican_tls.local"
PASSWORD = "the-admin-password"  # noqa: S105  (a test value)
TOKEN = "wct_" + "7c" * 16
# A certificate the simulated device never made: somebody else's.
OTHER = bytes(range(32))
RESTART = "button.wican_pro_sim_restart"


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse stub: the REAL client, the real questions."""
    return


def _bearer(secret: str) -> str:
    return f"Bearer {secret}"


def _api(sim: MeatPiDeviceSimulator) -> SimulatedDeviceApi:
    assert sim.api is not None
    return sim.api


def _entry(sim: MeatPiDeviceSimulator) -> MockConfigEntry:
    assert sim.entry is not None
    return sim.entry


def _certificate(api: SimulatedDeviceApi) -> bytes:
    assert api.certificate is not None
    return api.certificate


def _schemes(api: SimulatedDeviceApi, since: int = 0) -> set[str]:
    """The schemes of the requests the device served."""
    return {scheme for _, _, scheme in api.tls_seen[since:]}


def _secrets_in_clear(api: SimulatedDeviceApi) -> set[str]:
    """Every Authorization header that reached the device unencrypted."""
    served = {
        header
        for (_, _, scheme), (_, _, header) in zip(
            api.tls_seen, api.auth_seen, strict=True,
        )
        if scheme == "http" and header
    }
    return served | {header for _, _, header in api.redirected if header}


def _reauth_flows(hass: HomeAssistant, sim: MeatPiDeviceSimulator) -> list[dict[str, Any]]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
        and flow["context"].get("entry_id") == _entry(sim).entry_id
    ]


def _unreachable_issue(hass: HomeAssistant, sim: MeatPiDeviceSimulator) -> Any:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"webhook_registration_failed_{_entry(sim).entry_id}",
    )


async def _probe(hass: HomeAssistant, sim: MeatPiDeviceSimulator) -> None:
    """The probe a push asks for, and everything it starts."""
    await _async_request_capability_probe(hass, _entry(sim))
    await hass.async_block_till_done()


async def _device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    *,
    https: bool = True,
    password: str | None = None,
    holds_token: bool = False,
    kept: bool = False,
    redirect: bool = False,
    setup: bool = True,
) -> MeatPiDeviceSimulator:
    """A WiCAN PRO on firmware 6.0.0-beta.18.

    ``https`` False is a firmware before that. ``kept``: the entry keeps
    the device's certificate already. ``holds_token``: Home Assistant was
    given an app token earlier. ``redirect``: the device sends plain http
    on to https.
    """
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock)
    if https:
        api.enable_https()
    api.password = password
    if redirect:
        api.plain_http = "redirect"
    if holds_token:
        api.tokens[await async_device_token_name(hass)] = TOKEN
    if setup:
        await sim.async_setup(
            real_registration=True,
            token=TOKEN if holds_token else None,
            tls_fingerprint=api.certificate if kept else None,
        )
        await hass.async_block_till_done()
    return sim


# ---- a fingerprint, an address ---------------------------------------------------


def test_fingerprint_is_read_with_and_without_colons() -> None:
    """The device's page shows pairs with colons; the entry keeps plain hex."""
    text = format_fingerprint(OTHER)

    assert text == ":".join(f"{byte:02X}" for byte in OTHER)
    assert parse_fingerprint(text) == OTHER
    assert parse_fingerprint(text.lower()) == OTHER
    assert parse_fingerprint(OTHER.hex()) == OTHER
    for odd in (None, 5, "", "00:01", OTHER.hex()[:-2], OTHER.hex() + "00", "zz" * 32):
        assert parse_fingerprint(odd) is None


def test_the_https_address_of_a_device_address() -> None:
    """The same host and path, port 443."""
    url = secure_url("http://192.168.1.50:80/api/webhook?name=x")

    assert (url.scheme, url.host, url.port) == ("https", "192.168.1.50", 443)
    assert (url.path, url.query_string) == ("/api/webhook", "name=x")
    assert secure_url(BASE_URL).host == "wican_tls.local"


def test_where_a_request_of_an_entry_goes() -> None:
    """Without a kept certificate: the address as it is, and no argument."""
    endpoint = f"{BASE_URL}/api/webhook"
    plain = MockConfigEntry(domain=DOMAIN, data={})
    unreadable = MockConfigEntry(domain=DOMAIN, data={CONF_TLS_FINGERPRINT: "soon"})
    pinned = MockConfigEntry(domain=DOMAIN, data={CONF_TLS_FINGERPRINT: OTHER.hex()})

    assert device_request(plain, endpoint) == (endpoint, {})
    assert device_request(unreadable, URL(endpoint)) == (endpoint, {})
    assert entry_fingerprint(plain) is None
    assert entry_fingerprint(pinned) == OTHER
    address, tls = device_request(pinned, endpoint)
    assert (URL(address).scheme, URL(address).host) == ("https", "wican_tls.local")
    assert URL(address).path == "/api/webhook"
    assert list(tls) == ["ssl"]
    assert isinstance(tls["ssl"], Fingerprint)
    assert tls["ssl"].fingerprint == OTHER


def test_the_error_carries_what_the_device_showed() -> None:
    """Not a connection error: something answered."""
    changed = MeatPiApiCertificateError("another certificate", got=OTHER.hex())

    assert changed.got == OTHER.hex()
    assert MeatPiApiCertificateError("https is off").got is None
    assert isinstance(changed, MeatPiApiError)
    assert not isinstance(changed, MeatPiApiConnectionError)


# ---- which certificate does a device show ----------------------------------------


async def test_certificate_is_read_and_then_confirmed(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Two requests, no secret: any certificate first, then the named one only."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    shown = api.enable_https()
    api.password = PASSWORD  # the question needs no password

    assert await async_read_certificate(async_get_clientsession(hass), BASE_URL) == shown

    assert api.tls_seen == [("GET", "/api/auth/state", "https")] * 2
    assert api.authorization_of("GET", "/api/auth/state") == [None, None]
    # The second request was made under the fingerprint the first one named.
    last = aioclient_mock.wican_request_arguments
    assert isinstance(last["ssl"], Fingerprint)
    assert last["ssl"].fingerprint == shown
    assert last["allow_redirects"] is False


@pytest.mark.parametrize(
    "state",
    [
        "before_beta_18",
        "switched_off",
        "offline",
        "timeout",
        "garbage",
        "error",
        "names_another",
        "names_nothing",
    ],
)
async def test_no_certificate_is_read_from(
    hass: HomeAssistant, aioclient_mock: Any, state: str,
) -> None:
    """Every answer but a certificate that is named and shown is "none"."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    if state != "before_beta_18":
        api.enable_https()
    if state == "switched_off":
        api.https_running = False
    elif state in ("offline", "timeout", "garbage", "error"):
        api.mode = state
    elif state == "names_another":
        # what is named is not what the connection shows
        api.named_fingerprint = format_fingerprint(OTHER)
    elif state == "names_nothing":
        api.named_fingerprint = "soon"

    assert await async_read_certificate(async_get_clientsession(hass), BASE_URL) is None


async def test_no_certificate_is_read_from_an_answer_that_is_not_a_device(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Another machine at the address, or an answer without end."""
    session = async_get_clientsession(hass)
    for answer in (
        {"json": [1, 2]},
        {"json": {"https": "yes"}},
        {"json": {"https": {"fingerprint": 5}}},
        {"text": "x" * 5000},
    ):
        aioclient_mock.clear_requests()
        aioclient_mock.get("https://odd.local/api/auth/state", **answer)
        assert await async_read_certificate(session, "http://odd.local") is None


async def test_https_off_is_believed_from_the_device_only(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """A device that is asleep is not one without https, nor is another machine."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    session = async_get_clientsession(hass)

    # a firmware before 6.0.0-beta.18 has no such route
    assert await async_says_https_off(session, BASE_URL) is False
    api.enable_https()
    assert await async_says_https_off(session, BASE_URL) is False  # it runs
    api.https_running = False
    assert await async_says_https_off(session, BASE_URL) is True
    api.https_running = True
    api.plain_http = "redirect"
    assert await async_says_https_off(session, BASE_URL) is False  # "use https"
    api.plain_http = "serve"
    api.mode = "offline"
    assert await async_says_https_off(session, BASE_URL) is False
    # the question carries no secret and is never sent on
    assert _secrets_in_clear(api) == set()

    aioclient_mock.get(
        "http://other.local/api/auth/state", json={"https": {"running": False}},
    )
    assert await async_says_https_off(session, "http://other.local") is False
    aioclient_mock.get(
        "http://bare.local/api/auth/state", json={"password_set": False},
    )
    assert await async_says_https_off(session, "http://bare.local") is True


# ---- the client ------------------------------------------------------------------


async def test_client_with_a_certificate_speaks_https_to_it(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Every request goes to port 443, with the token, to that certificate."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    kept = api.enable_https()
    api.password = PASSWORD
    api.tokens["Home Assistant test"] = TOKEN
    client = MeatPiApiClient(
        async_get_clientsession(hass), BASE_URL, token=TOKEN, fingerprint=kept,
    )

    capabilities = await client.async_probe()
    await client.async_restart()

    assert capabilities is not None
    assert capabilities.has_component("data_logger")
    assert api.tls_seen == [
        ("GET", "/api/status", "https"),
        ("GET", "/api/settings", "https"),
        # the probe asks a device with the autopid component for its
        # trouble code report (a 404 on this firmware)
        ("GET", "/api/autopid/dtc", "https"),
        ("POST", "/api/restart", "https"),
    ]
    assert {header for _, _, header in api.auth_seen} == {_bearer(TOKEN)}
    assert _secrets_in_clear(api) == set()


async def test_client_without_a_certificate_speaks_plain_http_as_before(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Nothing changes for an entry that keeps no certificate."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.enable_https()

    await MeatPiApiClient(async_get_clientsession(hass), BASE_URL).async_restart()

    assert api.tls_seen == [("POST", "/api/restart", "http")]


async def test_another_certificate_gets_nothing(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """The request is not sent, and the error is not "the device is away"."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    kept = api.enable_https()
    shown = api.factory_reset()
    client = MeatPiApiClient(
        async_get_clientsession(hass), BASE_URL, token=TOKEN, fingerprint=kept,
    )

    with pytest.raises(MeatPiApiCertificateError) as changed:
        await client.async_restart()
    with pytest.raises(MeatPiApiCertificateError):
        await client.async_probe()

    assert changed.value.got == shown.hex()
    assert TOKEN not in str(changed.value)
    assert api.calls == []  # the device, or whoever it is, saw nothing
    assert api.tls_refused == ["/api/restart", "/api/status"]


async def test_client_does_not_follow_a_device_that_sends_it_on(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """A 307 to https is told apart: the certificate has to be learned first."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.enable_https()
    api.plain_http = "redirect"
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    with pytest.raises(MeatPiApiHttpsRequiredError) as sent_on:
        await client.async_probe()

    assert sent_on.value.status == 307
    assert api.redirected == [("GET", "/api/status", None)]
    assert api.calls == []  # nothing followed the redirect
    # The question about a password is answered "no": its answer is no 401.
    assert await client.async_auth_required() is False


async def test_any_other_redirect_is_an_error_and_is_not_followed(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Only "the same address with https" is understood."""
    session = async_get_clientsession(hass)
    aioclient_mock.post(
        "http://odd.local/api/restart",
        status=302,
        headers={"Location": "http://elsewhere.example/api/restart"},
    )
    aioclient_mock.get(
        "http://odd.local/api/status",
        status=301,
        headers={"Location": "http://elsewhere.example/api/status"},
    )
    # a device that is spoken to over https already and still sends on
    aioclient_mock.post(
        "https://odd.local/api/restart",
        status=307,
        headers={"Location": "https://elsewhere.example/api/restart"},
    )

    with pytest.raises(MeatPiApiError) as plain:
        await MeatPiApiClient(session, "http://odd.local").async_restart()
    with pytest.raises(MeatPiApiError) as secure:
        await MeatPiApiClient(
            session, "http://odd.local", fingerprint=OTHER,
        ).async_restart()

    assert plain.value.status == 302
    assert secure.value.status == 307
    for error in (plain.value, secure.value):
        assert not isinstance(error, MeatPiApiHttpsRequiredError)
    # for the probe such an answer is a device that is no firmware V6
    probed = await MeatPiApiClient(session, "http://odd.local").async_probe()
    assert probed == LEGACY_CAPABILITIES
    assert len(aioclient_mock.mock_calls) == 3  # nobody went elsewhere


async def test_probe_meets_the_redirect_or_another_certificate_at_its_second_request(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """The setting was changed, or the device reset, between the two requests."""
    session = async_get_clientsession(hass)
    status = {"bits": {}, "version": "6.0.1"}
    aioclient_mock.get("http://first.local/api/status", json=status)
    aioclient_mock.get(
        "http://first.local/api/settings",
        status=307,
        headers={"Location": "https://first.local/api/settings"},
    )
    aioclient_mock.get("https://second.local/api/status", json=status)
    aioclient_mock.get(
        "https://second.local/api/settings",
        exc=ServerFingerprintMismatch(OTHER, bytes(32), "second.local", 443),
    )

    with pytest.raises(MeatPiApiHttpsRequiredError):
        await MeatPiApiClient(session, "http://first.local").async_probe()
    with pytest.raises(MeatPiApiCertificateError) as changed:
        await MeatPiApiClient(
            session, "http://second.local", fingerprint=OTHER,
        ).async_probe()

    assert changed.value.got == bytes(32).hex()


# ---- the first contact of an entry -----------------------------------------------


async def test_device_with_https_gets_its_certificate_kept_at_the_first_contact(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """An entry of an earlier release, a device just updated: nobody is asked."""
    sim = await _device(hass, hass_client, aioclient_mock)
    api = _api(sim)
    runtime = _entry(sim).runtime_data

    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert runtime.probe_successful
    assert not runtime.certificate_changed
    assert runtime.capabilities.has_component("data_logger")
    assert sim.firmware.enabled
    assert _reauth_flows(hass, sim) == []
    # What went in clear went before the certificate was kept: the probe
    # over https, whose answer counts, comes after all of it.
    clear = [
        index for index, (_, _, scheme) in enumerate(api.tls_seen) if scheme == "http"
    ]
    assert clear
    assert max(clear) < api.tls_seen.index(("GET", "/api/status", "https"))
    # From then on everything is https, to that certificate.
    seen = len(api.tls_seen)
    await hass.services.async_call(
        "button", "press", {"entity_id": RESTART}, blocking=True,
    )
    assert api.tls_seen[seen:] == [("POST", "/api/restart", "https")]
    assert api.tls_refused == []


async def test_token_of_an_earlier_entry_travels_in_clear_for_the_last_time(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The first contact is the one that finds out; after it the token is safe."""
    sim = await _device(
        hass, hass_client, aioclient_mock, password=PASSWORD, holds_token=True,
    )
    api = _api(sim)

    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert _secrets_in_clear(api) == {_bearer(TOKEN)}
    seen, sent = len(api.tls_seen), len(api.redirected)
    await _probe(hass, sim)
    await hass.services.async_call(
        "button", "press", {"entity_id": RESTART}, blocking=True,
    )
    assert _schemes(api, seen) == {"https"}
    assert len(api.tls_seen) > seen
    assert len(api.redirected) == sent
    assert _reauth_flows(hass, sim) == []


@pytest.mark.parametrize("state", ["before_beta_18", "switched_off"])
async def test_device_without_https_is_spoken_to_in_clear_as_before(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any, state: str,
) -> None:
    """Nothing listens on port 443: no certificate, no question, plain http."""
    sim = await _device(
        hass, hass_client, aioclient_mock, https=state == "switched_off", setup=False,
    )
    api = _api(sim)
    api.https_running = False

    await sim.async_setup(real_registration=True)
    await hass.async_block_till_done()

    runtime = _entry(sim).runtime_data
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    assert _schemes(api) == {"http"}
    assert runtime.probe_successful
    assert runtime.capabilities.has_component("data_logger")
    assert sim.firmware.enabled
    assert _reauth_flows(hass, sim) == []


async def test_legacy_device_is_not_asked_about_a_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A firmware without the HTTP API has no port 443 to ask."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_legacy")
    sim.attach_api(aioclient_mock)

    await sim.async_setup()
    await hass.async_block_till_done()

    assert _entry(sim).runtime_data.capabilities == LEGACY_CAPABILITIES
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    asked = [call[1] for call in aioclient_mock.mock_calls]
    assert asked
    assert {url.scheme for url in asked} == {"http"}
    assert all(url.path != "/api/auth/state" for url in asked)


async def test_device_that_sends_plain_http_on_is_spoken_to_over_https(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """ "Plain http from the home network" on "Redirected": it keeps working."""
    sim = await _device(hass, hass_client, aioclient_mock, redirect=True)
    api = _api(sim)
    runtime = _entry(sim).runtime_data

    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert api.redirected, "the device was asked in clear first"
    assert _schemes(api) == {"https"}  # nothing was served in clear
    assert runtime.probe_successful
    assert runtime.capabilities.has_component("data_logger")
    assert sim.firmware.enabled
    assert _unreachable_issue(hass, sim) is None
    assert _reauth_flows(hass, sim) == []


async def test_redirect_met_by_the_probe_is_learned_there(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The probe is the first to ask: it keeps the certificate and asks again."""
    sim = await _device(
        hass, hass_client, aioclient_mock, redirect=True, setup=False,
    )
    api = _api(sim)

    await sim.async_setup()  # the registration is a stub here
    await hass.async_block_till_done()

    runtime = _entry(sim).runtime_data
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert api.redirected == [("GET", "/api/status", None)]
    assert api.tls_seen[:4] == [
        ("GET", "/api/auth/state", "https"),
        ("GET", "/api/auth/state", "https"),
        ("GET", "/api/status", "https"),
        ("GET", "/api/settings", "https"),
    ]
    assert _schemes(api) == {"https"}
    assert runtime.probe_successful
    assert runtime.capabilities.has_component("data_logger")


async def test_certificate_kept_meanwhile_is_the_one_that_counts(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The registration and the probe ask side by side: one certificate is kept."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    api.https_running = False
    await sim.async_setup(real_registration=True)
    await hass.async_block_till_done()
    api.https_running = True
    api.plain_http = "redirect"
    entry = _entry(sim)
    kept: list[str] = []

    async def _meanwhile(session: Any, base_url: str) -> bytes | None:
        """The probe kept the certificate while the registration asked."""
        digest = await async_read_certificate(session, base_url)
        assert digest is not None
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TLS_FINGERPRINT: digest.hex()},
        )
        kept.append(entry.data[CONF_TLS_FINGERPRINT])
        # what this question itself read is something else: it must not win
        return OTHER

    with patch(
        "custom_components.wican.async_read_certificate", side_effect=_meanwhile,
    ):
        assert await _async_register_webhook_on_device(hass, entry) is True

    assert kept == [_certificate(api).hex()]
    assert entry.data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert api.tls_seen[-1] == ("POST", "/api/webhook", "https")
    assert api.tls_refused == []


async def test_redirect_met_by_the_registration_is_learned_there(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The setting was switched on after the entry was set up in clear."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    api.https_running = False
    await sim.async_setup(real_registration=True)
    await hass.async_block_till_done()
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    api.https_running = True
    api.plain_http = "redirect"
    seen = len(api.tls_seen)

    assert await _async_register_webhook_on_device(hass, _entry(sim)) is True

    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert [(method, path) for method, path, _ in api.redirected] == [
        ("POST", "/api/webhook"),
    ]
    assert api.tls_seen[seen : seen + 3] == [
        ("GET", "/api/auth/state", "https"),
        ("GET", "/api/auth/state", "https"),
        ("POST", "/api/webhook", "https"),
    ]
    assert _schemes(api, seen) == {"https"}
    assert sim.firmware.enabled


async def test_redirect_without_a_certificate_to_learn_fails_the_registration(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The device names a certificate it does not show: nothing is kept."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    api.https_running = False
    await sim.async_setup(real_registration=True)
    await hass.async_block_till_done()
    api.https_running = True
    api.plain_http = "redirect"
    api.named_fingerprint = format_fingerprint(OTHER)
    posts = api.count("POST", "/api/webhook")

    assert await _async_register_webhook_on_device(hass, _entry(sim), 1) is False

    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    assert api.count("POST", "/api/webhook") == posts
    assert not _entry(sim).runtime_data.certificate_changed


async def test_password_of_a_device_with_https_travels_encrypted(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The 401 of the first contact keeps the certificate before anybody types."""
    sim = await _device(hass, hass_client, aioclient_mock, password=PASSWORD)
    api = _api(sim)

    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    flows = _reauth_flows(hass, sim)
    assert [flow["step_id"] for flow in flows] == ["reauth_confirm"]
    seen = len(api.tls_seen)

    done = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "reauth_successful"
    assert api.tls_seen[seen] == ("POST", "/api/auth/token", "https")
    assert _schemes(api, seen) == {"https"}
    assert _secrets_in_clear(api) == set()  # neither the password nor the token
    token = api.tokens[await async_device_token_name(hass)]
    assert _entry(sim).data[CONF_TOKEN] == token
    assert _entry(sim).runtime_data.capabilities.has_component("data_logger")
    assert sim.firmware.enabled


async def test_reauth_keeps_a_certificate_the_device_has_by_then(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """HTTPS was switched on between the 401 and the password: it is used."""
    sim = await _device(
        hass, hass_client, aioclient_mock, password=PASSWORD, setup=False,
    )
    api = _api(sim)
    api.https_running = False
    await sim.async_setup(real_registration=True)
    await hass.async_block_till_done()
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    flow = _reauth_flows(hass, sim)[0]
    api.https_running = True
    seen = len(api.tls_seen)

    done = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert done["reason"] == "reauth_successful"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert CONF_TOKEN in _entry(sim).data
    assert ("POST", "/api/auth/token", "https") in api.tls_seen[seen:]
    assert _schemes(api, seen) == {"https"}
    assert _secrets_in_clear(api) == set()


# ---- an entry that keeps a certificate -------------------------------------------


async def test_entry_with_a_certificate_never_speaks_in_clear(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Probe, registration, a command, the history: all to the kept certificate."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    api.export_supported = True

    await hass.services.async_call(
        "button", "press", {"entity_id": RESTART}, blocking=True,
    )
    await async_sync_history(hass, _entry(sim))

    assert _schemes(api) == {"https"}
    assert {route for _, route, _ in api.tls_seen} >= {
        "/api/status", "/api/settings", "/api/webhook", "/api/restart",
        "/api/logger/export",
    }
    assert {header for _, _, header in api.auth_seen} == {_bearer(TOKEN)}
    assert _secrets_in_clear(api) == set()
    assert api.redirected == []
    assert api.tls_refused == []
    assert sim.firmware.enabled
    assert _reauth_flows(hass, sim) == []
    # no question about a certificate is asked of a device whose one is kept
    assert api.count("GET", "/api/auth/state") == 0


async def test_another_certificate_asks_the_user_and_sends_nothing(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A factory reset of the device, or somebody in between: not "legacy"."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    kept = _certificate(api)
    runtime = _entry(sim).runtime_data
    shown = api.factory_reset()
    served = len(api.calls)

    await _probe(hass, sim)

    flows = _reauth_flows(hass, sim)
    assert [flow["step_id"] for flow in flows] == ["certificate"]
    assert runtime.certificate_changed
    assert not runtime.probe_successful
    # Not legacy firmware and not away: the control entities stay.
    assert runtime.capabilities.has_component("data_logger")
    assert hass.states.get(RESTART) is not None
    assert _unreachable_issue(hass, sim) is None
    # The token went nowhere. All that was served since is the question
    # which certificate the device shows, and that one carries no secret.
    assert api.tls_refused == ["/api/status"]
    assert set(api.calls[served:]) == {("GET", "/api/auth/state")}
    assert set(api.authorization_of("GET", "/api/auth/state")) == {None}
    assert _secrets_in_clear(api) == set()
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == kept.hex()

    form = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert form["type"] == FlowResultType.FORM
    assert form["step_id"] == "certificate"
    assert form["description_placeholders"] == {
        "name": _entry(sim).title,
        "kept": format_fingerprint(kept),
        "shown": format_fingerprint(shown),
    }

    done = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {})
    await hass.async_block_till_done()

    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "certificate_accepted"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == shown.hex()
    runtime = _entry(sim).runtime_data  # the entry was loaded again
    assert not runtime.certificate_changed
    assert runtime.probe_successful
    assert sim.firmware.enabled  # the device that was reset is registered again
    assert _reauth_flows(hass, sim) == []
    assert _schemes(api) == {"https"}


async def test_nothing_goes_on_asking_a_device_whose_certificate_waits(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """No registration, no catch-up, and a second probe opens no second flow."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    runtime = _entry(sim).runtime_data
    api.factory_reset()
    await _probe(hass, sim)
    refused = list(api.tls_refused)

    assert await _async_register_webhook_on_device(hass, _entry(sim)) is False
    runtime.last_history_sync = 0.0
    _schedule_history_sync(hass, _entry(sim), HISTORY_TRIGGER_PUSH)
    await hass.async_block_till_done()

    assert api.tls_refused == refused
    assert runtime.last_history_sync == 0.0  # no catch-up was booked
    await _probe(hass, sim)
    assert len(_reauth_flows(hass, sim)) == 1  # still the one flow


async def test_what_is_kept_is_the_certificate_that_was_shown(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Not whatever answers at the moment of the click."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    shown = api.factory_reset()
    await _probe(hass, sim)
    flow = _reauth_flows(hass, sim)[0]
    api.factory_reset()  # ... and once more before the user confirms

    done = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()

    assert done["reason"] == "certificate_accepted"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == shown.hex()
    # which the device no longer shows: the user is asked again
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]
    assert _entry(sim).runtime_data.certificate_changed


async def test_kept_certificate_that_answers_again_closes_the_question(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Whoever was in between is gone: the next probe heals it."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    kept = _certificate(api)
    runtime = _entry(sim).runtime_data
    api.certificate = OTHER
    await _probe(hass, sim)
    assert len(_reauth_flows(hass, sim)) == 1
    posts = api.count("POST", "/api/webhook")
    api.certificate = kept

    await _probe(hass, sim)

    assert not runtime.certificate_changed
    assert runtime.probe_successful
    assert _reauth_flows(hass, sim) == []
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == kept.hex()
    # the registration that had waited
    assert api.count("POST", "/api/webhook") == posts + 1


async def test_user_who_opens_the_question_late_finds_nothing_to_decide(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The kept certificate answers again when the dialog is opened."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    kept = _certificate(api)
    api.certificate = OTHER
    await _probe(hass, sim)
    flow = _reauth_flows(hass, sim)[0]
    api.certificate = kept

    result = await hass.config_entries.flow.async_configure(flow["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "certificate_unchanged"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == kept.hex()
    assert not _entry(sim).runtime_data.certificate_changed
    assert _reauth_flows(hass, sim) == []


async def test_question_about_a_device_that_went_away_ends_without_a_change(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Nothing to compare: the next contact asks again."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    kept = _certificate(api)
    api.factory_reset()
    await _probe(hass, sim)
    flow = _reauth_flows(hass, sim)[0]
    api.mode = "offline"

    result = await hass.config_entries.flow.async_configure(flow["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "certificate_no_answer"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == kept.hex()
    assert _entry(sim).runtime_data.certificate_changed
    api.mode = "ok"
    await _probe(hass, sim)
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]


async def test_device_with_a_certificate_that_is_asleep_is_only_away(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """No answer on port 443 and none in clear: nobody is asked anything."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    runtime = _entry(sim).runtime_data
    api.mode = "offline"

    await _probe(hass, sim)

    assert not runtime.probe_successful
    assert not runtime.certificate_changed
    assert runtime.capabilities.has_component("data_logger")
    assert _reauth_flows(hass, sim) == []
    assert CONF_TLS_FINGERPRINT in _entry(sim).data


async def test_https_switched_off_is_asked_about_and_then_dropped(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Never a silent return to plain http: the device says it, the user agrees."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    kept = _certificate(api)
    runtime = _entry(sim).runtime_data
    api.https_running = False

    await _probe(hass, sim)

    flows = _reauth_flows(hass, sim)
    assert [flow["step_id"] for flow in flows] == ["certificate_off"]
    assert runtime.certificate_changed
    assert runtime.capabilities.has_component("data_logger")
    assert _secrets_in_clear(api) == set()  # the question in clear carries nothing
    form = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert form["step_id"] == "certificate_off"
    assert form["description_placeholders"] == {
        "name": _entry(sim).title, "kept": format_fingerprint(kept),
    }
    seen = len(api.tls_seen)

    done = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {})
    await hass.async_block_till_done()

    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "certificate_dropped"
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    runtime = _entry(sim).runtime_data  # the entry was loaded again
    assert not runtime.certificate_changed
    assert runtime.probe_successful
    assert _schemes(api, seen) == {"http"}
    assert _reauth_flows(hass, sim) == []


async def test_https_switched_off_is_not_called_unreachable(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The registration fails beside the probe, and says nothing wrong.

    A device that does not hold its webhook settings yet (this entry never
    registered) and does not answer gets the "cannot be reached" repair.
    Not this one: the probe found out why it does not answer.
    """
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    api.https_running = False

    await sim.async_setup(real_registration=True, tls_fingerprint=_certificate(api))
    await hass.async_block_till_done()

    runtime = _entry(sim).runtime_data
    assert not sim.firmware.enabled
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate_off"]
    assert runtime.certificate_changed
    assert runtime.registration_failed
    assert _unreachable_issue(hass, sim) is None
    assert _secrets_in_clear(api) == set()


async def test_https_switched_back_on_closes_the_question(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The other way out of that dialog: the kept certificate answers again."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    api.https_running = False
    await _probe(hass, sim)
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate_off"]
    api.https_running = True

    await _probe(hass, sim)

    assert not _entry(sim).runtime_data.certificate_changed
    assert _reauth_flows(hass, sim) == []
    assert CONF_TLS_FINGERPRINT in _entry(sim).data


async def test_probe_that_met_another_certificate_after_an_unload_changes_nothing(
    hass: HomeAssistant,
) -> None:
    """The entry was unloaded while the probe was on its way: nobody is asked."""
    entry = MagicMock(spec=["entry_id", "title", "data", "async_start_reauth"])

    _probe_met_another_certificate(hass, entry, OTHER.hex())

    entry.async_start_reauth.assert_not_called()


async def test_the_certificate_questions_never_break_a_probe(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Whatever goes wrong while asking: the device is spoken to as before."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    with patch(
        "custom_components.wican.async_read_certificate",
        side_effect=RuntimeError("odd"),
    ):
        await sim.async_setup(real_registration=True)
        await hass.async_block_till_done()
    runtime = _entry(sim).runtime_data
    assert CONF_TLS_FINGERPRINT not in _entry(sim).data
    assert runtime.probe_successful
    assert runtime.capabilities.has_component("data_logger")

    # ... and a device with a kept certificate that is away stays "away"
    hass.config_entries.async_update_entry(
        _entry(sim),
        data={**_entry(sim).data, CONF_TLS_FINGERPRINT: _certificate(api).hex()},
    )
    api.mode = "offline"
    with patch(
        "custom_components.wican.async_says_https_off",
        side_effect=RuntimeError("odd"),
    ):
        await _probe(hass, sim)
    assert not runtime.certificate_changed
    assert _reauth_flows(hass, sim) == []


# ---- the requests that do not go through the client -------------------------------


async def test_registration_that_meets_another_certificate_asks_and_is_not_unreachable(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """One attempt, no backoff, no "device cannot be reached" repair."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    runtime = _entry(sim).runtime_data
    api.factory_reset()
    posts = api.count("POST", "/api/webhook")

    assert await _async_register_webhook_on_device(hass, _entry(sim)) is False
    await hass.async_block_till_done()

    assert api.count("POST", "/api/webhook") == posts
    assert api.tls_refused == ["/api/webhook"]
    assert runtime.registration_failed
    assert runtime.certificate_changed
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]
    assert _unreachable_issue(hass, sim) is None


async def test_command_to_a_device_with_another_certificate_says_so(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A button press finds it: the message names the reason, the user is asked."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    api.factory_reset()

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "button", "press", {"entity_id": RESTART}, blocking=True,
        )
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_certificate_changed"
    assert api.restart_calls == 0
    assert _entry(sim).runtime_data.certificate_changed
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]


async def test_catch_up_that_meets_another_certificate_asks(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The history catch-up says what is wrong; the rows wait on the card."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    api.export_supported = True
    api.factory_reset()
    served = len(api.calls)  # the catch-up at setup asked the device already

    result = await async_sync_history(hass, _entry(sim))
    await hass.async_block_till_done()

    assert not result.ran
    assert any("fetch failed" in error for error in result.errors)
    assert ("GET", "/api/logger/export") not in api.calls[served:]
    assert "/api/logger/export" in api.tls_refused
    assert _entry(sim).runtime_data.certificate_changed
    assert len(_reauth_flows(hass, sim)) == 1


async def test_firmware_upload_goes_to_the_kept_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The firmware file is a request to the device like any other."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    entity = MeatPiUpdateEntity(_entry(sim))
    entity.hass = hass

    await entity._upload_firmware_to_device(  # noqa: SLF001
        b"firmware", "wican-fw_obd_pro_v600p.bin",
    )

    assert api.tls_seen[-1] == ("POST", "/api/ota/upload", "https")
    assert api.authorization_of("POST", "/api/ota/upload") == [_bearer(TOKEN)]
    assert _secrets_in_clear(api) == set()


async def test_firmware_is_not_uploaded_to_another_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Not "no such route": the legacy route is not tried, the user is asked."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    api.factory_reset()
    entity = MeatPiUpdateEntity(_entry(sim))
    entity.hass = hass
    entity.entity_id = "update.wican_pro_sim_firmware"

    with (
        patch.object(
            entity, "_download_firmware", return_value=(b"firmware", "fw.bin"),
        ),
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError) as refused,
    ):
        await entity.async_install("6.0.0", backup=False)
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_certificate_changed"
    assert api.count("POST", "/api/ota/upload") == 0
    assert api.count("POST", "/upload/ota.bin") == 0
    assert api.tls_refused == ["/api/ota/upload"]
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]


async def test_removed_entry_is_released_over_https(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The webhook is cleared and the token given back, encrypted."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    seen = len(api.tls_seen)

    await hass.config_entries.async_remove(_entry(sim).entry_id)
    await hass.async_block_till_done()

    assert _schemes(api, seen) == {"https"}
    assert {(method, path) for method, path, _ in api.tls_seen[seen:]} >= {
        ("DELETE", "/api/webhook"), ("DELETE", "/api/auth/token"),
    }
    assert not sim.firmware.enabled
    assert api.tokens == {}
    assert _secrets_in_clear(api) == set()


async def test_diagnostics_show_the_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A fingerprint is no secret: it is there to compare with the device's page."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)

    kept = await async_get_config_entry_diagnostics(hass, _entry(sim))
    api.factory_reset()
    await _probe(hass, sim)
    changed = await async_get_config_entry_diagnostics(hass, _entry(sim))

    text = format_fingerprint(bytes.fromhex(_entry(sim).data[CONF_TLS_FINGERPRINT]))
    assert kept["tls"] == {
        "certificate_kept": True, "fingerprint": text, "certificate_changed": False,
    }
    assert changed["tls"] == {
        "certificate_kept": True, "fingerprint": text, "certificate_changed": True,
    }


async def test_diagnostics_of_an_entry_without_a_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A device before firmware 6.0.0-beta.18: one line says so."""
    sim = await _device(hass, hass_client, aioclient_mock, https=False)

    diagnostics = await async_get_config_entry_diagnostics(hass, _entry(sim))

    assert diagnostics["tls"] == {
        "certificate_kept": False, "fingerprint": None, "certificate_changed": False,
    }


# ---- adding a device --------------------------------------------------------------


async def test_user_flow_keeps_the_certificate_before_it_asks_for_the_password(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A device added today never hears its password, or its token, in clear."""
    sim = await _device(
        hass, hass_client, aioclient_mock, password=PASSWORD, setup=False,
    )
    api = _api(sim)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )

    asked = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
    )
    assert asked["type"] == FlowResultType.FORM
    assert asked["step_id"] == "auth"
    # the certificate first, then "do you want a password", over https already
    assert api.tls_seen == [
        ("GET", "/api/auth/state", "https"),
        ("GET", "/api/auth/state", "https"),
        ("GET", "/api/status", "https"),
    ]

    created = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert created["data"][CONF_TOKEN] == api.tokens[await async_device_token_name(hass)]
    assert CONF_PASSWORD not in created["data"]
    assert _schemes(api) == {"https"}
    assert _secrets_in_clear(api) == set()
    assert api.redirected == []
    # the entry that was set up from it registered and probed over https
    assert sim.firmware.enabled
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


@pytest.mark.parametrize("state", ["open", "redirect"])
async def test_user_flow_adds_an_open_device_with_its_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any, state: str,
) -> None:
    """No password step; the certificate is in the entry from the start."""
    sim = await _device(
        hass, hass_client, aioclient_mock, redirect=state == "redirect", setup=False,
    )
    api = _api(sim)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )

    created = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
    )
    await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert CONF_TOKEN not in created["data"]
    assert _schemes(api) == {"https"}
    assert api.redirected == []  # it was never asked in clear
    assert sim.firmware.enabled


@pytest.mark.parametrize("state", ["before_beta_18", "offline"])
async def test_user_flow_adds_a_device_without_https_as_before(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any, state: str,
) -> None:
    """No certificate to keep: the entry speaks plain http."""
    sim = await _device(
        hass, hass_client, aioclient_mock, https=state != "before_beta_18", setup=False,
    )
    if state == "offline":
        _api(sim).mode = "offline"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )

    with patch(
        "custom_components.wican._async_register_webhook_on_device", return_value=True,
    ):
        created = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TLS_FINGERPRINT not in created["data"]


async def test_password_is_not_sent_to_a_device_that_changed_its_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Between the question and the answer somebody else took the address."""
    sim = await _device(
        hass, hass_client, aioclient_mock, password=PASSWORD, setup=False,
    )
    api = _api(sim)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )
    asked = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
    )
    assert asked["step_id"] == "auth"
    api.certificate = OTHER

    refused = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD},
    )

    assert refused["type"] == FlowResultType.FORM
    assert refused["errors"] == {"base": "certificate_changed"}
    assert api.count("POST", "/api/auth/token") == 0
    assert api.tls_refused == ["/api/auth/token"]
    assert _secrets_in_clear(api) == set()
    assert hass.config_entries.async_entries(DOMAIN) == []


def _discovery(sim: MeatPiDeviceSimulator) -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(
        ip_address=sim.ip,
        ip_addresses=[sim.ip],
        hostname=f"{sim.hostname}.",
        name="WiCAN-WebServer._wican._tcp.local.",
        port=80,
        type="_wican._tcp.local.",
        properties={"mac": sim.mac.encode(), "device_id": (sim.device_id or "").encode()},
    )


async def test_discovered_device_keeps_its_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The confirm step learns it; the password step that follows uses it."""
    sim = await _device(
        hass, hass_client, aioclient_mock, password=PASSWORD, setup=False,
    )
    api = _api(sim)
    with patch("homeassistant.components.onboarding.async_is_onboarded", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_discovery(sim),
        )
        assert result["step_id"] == "zeroconf_confirm"
        asked = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert asked["step_id"] == "auth"
        created = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: PASSWORD},
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert CONF_TOKEN in created["data"]
    assert _schemes(api) == {"https"}
    assert _secrets_in_clear(api) == set()


async def test_discovered_during_onboarding_keeps_the_certificate_without_a_question(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Nobody can type during onboarding; the certificate needs nobody."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    api = _api(sim)
    with patch("homeassistant.components.onboarding.async_is_onboarded", return_value=False):
        created = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_discovery(sim),
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert _schemes(api) == {"https"}


async def test_reauth_that_meets_another_certificate_asks_about_it_first(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The password is not sent to whoever answers; the certificate comes first."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    kept = _certificate(api)
    api.change_password("another-password")  # the stored token dies
    await _probe(hass, sim)
    flow = _reauth_flows(hass, sim)[0]
    assert flow["step_id"] == "reauth_confirm"
    api.certificate = OTHER

    asked = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: "another-password"},
    )

    assert asked["type"] == FlowResultType.FORM
    assert asked["step_id"] == "certificate"
    assert asked["description_placeholders"] == {
        "name": _entry(sim).title,
        "kept": format_fingerprint(kept),
        "shown": format_fingerprint(OTHER),
    }
    assert api.count("POST", "/api/auth/token") == 0
    assert "/api/auth/token" in api.tls_refused
    assert _secrets_in_clear(api) == set()

    done = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()

    assert done["reason"] == "certificate_accepted"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == OTHER.hex()
    # The device still wants its password: that question is asked next,
    # and its answer travels to the certificate that was just confirmed.
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["reauth_confirm"]


async def test_reconfigure_leaves_the_certificate_alone(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A new address is the same device: its certificate says so."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    result = await _entry(sim).start_reconfigure_flow(hass)

    done = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
    )
    await hass.async_block_till_done()

    assert done["reason"] == "reconfigure_successful"
    assert _entry(sim).data[CONF_TLS_FINGERPRINT] == _certificate(api).hex()
    assert _schemes(api) == {"https"}


async def test_the_certificate_questions_never_fail_a_flow(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Whatever goes wrong while asking, the answer is "no certificate"."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL, "http://second.local"])
    shown = api.enable_https()
    api.unreachable_hosts.add("wican_tls.local")
    both = [BASE_URL, "http://second.local"]

    # the first address is silent, the second one answers
    assert await _flow_learn_certificate(hass, both) == shown
    assert await _async_shown_certificate(hass, both) == (shown, True)
    assert await _flow_learn_certificate(hass, []) is None
    api.https_running = False
    assert await _async_shown_certificate(hass, both) == (None, True)
    with (
        patch(
            "custom_components.wican.config_flow.async_read_certificate",
            side_effect=RuntimeError("odd"),
        ),
        patch(
            "custom_components.wican.config_flow.async_says_https_off",
            side_effect=RuntimeError("odd"),
        ),
    ):
        assert await _flow_learn_certificate(hass, both) is None
        assert await _async_shown_certificate(hass, both) == (None, False)
