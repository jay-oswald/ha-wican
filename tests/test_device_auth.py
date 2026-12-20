"""A device with its admin password on (firmware 6.0.0-beta.16, GitHub issue #1106).

The report: with the admin password on, the device refuses every request
without it (401), and the integration had no way to send one. The capability
probe read the 401 as "legacy firmware", so the control buttons and the
history catch-up went away without a word; the webhook registration and a
firmware upload were refused, and the repair said "device unreachable".

The integration never stores the password. It exchanges it once for an app
token the device hands out (``POST /api/auth/token``), keeps the token in
the config entry and sends it with every request to the device, and to the
device only.

Everything here runs through the device simulator (its password mode and
its token routes), the integration's real client, its real probe and its
real registration.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_TOKEN, CONF_WEBHOOK_ID
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import pytest

from custom_components.wican import (
    _async_register_webhook_on_device,
    _async_request_capability_probe,
    _async_revoke_device_token,
    _probe_refused,
)
from custom_components.wican.api import LEGACY_CAPABILITIES, MeatPiApiClient
from custom_components.wican.config_flow import _async_device_wants_password
from custom_components.wican.const import DOMAIN, SERVICE_SAVE_GPX
from custom_components.wican.diagnostics import async_get_config_entry_diagnostics
from custom_components.wican.exceptions import MeatPiApiAuthError, MeatPiApiError
from custom_components.wican.helpers import async_device_token_name
from custom_components.wican.history import async_sync_history
from custom_components.wican.update import MeatPiUpdateEntity
from tests.conftest import MockConfigEntry
from tests.device_sim import MeatPiDeviceSimulator, SimulatedDeviceApi

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

pytestmark = pytest.mark.real_webhook_registration

BASE_URL = "http://wican_auth.local"
PASSWORD = "the-admin-password"  # noqa: S105  (a test value)
TOKEN = "wct_" + "5a" * 16


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse probe stub: run the REAL API client."""
    return


def _bearer(secret: str) -> str:
    return f"Bearer {secret}"


def _reauth_flows(hass: HomeAssistant, sim: MeatPiDeviceSimulator) -> list[dict[str, Any]]:
    assert sim.entry is not None
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
        and flow["context"].get("entry_id") == sim.entry.entry_id
    ]


async def _device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    *,
    password: str | None = PASSWORD,
    holds_token: bool = False,
    setup: bool = True,
) -> MeatPiDeviceSimulator:
    """A WiCAN PRO with its admin password on.

    ``holds_token``: Home Assistant was given an app token earlier (the
    entry holds it, the device knows it under this instance's name).
    """
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock)
    api.password = password
    if holds_token:
        api.tokens[await async_device_token_name(hass)] = TOKEN
    if setup:
        await sim.async_setup(
            real_registration=True, token=TOKEN if holds_token else None,
        )
        await hass.async_block_till_done()
    return sim


def _api(sim: MeatPiDeviceSimulator) -> SimulatedDeviceApi:
    assert sim.api is not None
    return sim.api


# ---- the client ---------------------------------------------------------------


async def test_probe_reads_a_401_as_a_password_request_not_as_legacy(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """The report: a 401 made the probe answer "legacy firmware"."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    with pytest.raises(MeatPiApiAuthError) as refused:
        await client.async_probe()

    assert refused.value.status == 401
    assert PASSWORD not in str(refused.value)


async def test_probe_refused_between_its_two_requests(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """The password was switched on after /api/status had answered."""
    aioclient_mock.get(f"{BASE_URL}/api/status", json={"bits": {}, "version": "6.0.1"})
    aioclient_mock.get(
        f"{BASE_URL}/api/settings", status=401, json={"error": "password required"},
    )

    with pytest.raises(MeatPiApiAuthError):
        await MeatPiApiClient(async_get_clientsession(hass), BASE_URL).async_probe()


async def test_client_sends_its_token_with_every_request(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """A client that holds an app token is answered as on an open device."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    api.tokens["Home Assistant test"] = TOKEN
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL, token=TOKEN)

    capabilities = await client.async_probe()
    await client.async_restart()
    await client.async_get_logger_status()

    assert capabilities is not None
    assert capabilities.has_http_api
    assert capabilities.has_component("data_logger")
    # status, settings, the trouble code question of the probe, restart, logger
    assert len(api.auth_seen) == 5
    assert {header for _, _, header in api.auth_seen} == {_bearer(TOKEN)}


async def test_open_device_is_asked_without_a_header(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Nothing changes for a device without an admin password."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    capabilities = await client.async_probe()

    assert capabilities is not None
    assert capabilities.has_http_api
    assert {header for _, _, header in api.auth_seen} == {None}
    # No headers argument at all: the request is the one it always was.
    assert all(call[3] is None for call in aioclient_mock.mock_calls)


async def test_password_is_exchanged_for_a_token(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """The password goes out once, as a Bearer secret, and a token comes back."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    token = await client.async_create_token(PASSWORD, "Home Assistant 1a2b3c4d")

    assert token == api.tokens["Home Assistant 1a2b3c4d"]
    assert token.startswith("wct_")
    assert api.authorization_of("POST", "/api/auth/token") == [_bearer(PASSWORD)]
    # The same name again: that name's token is replaced, not a second one.
    again = await client.async_create_token(PASSWORD, "Home Assistant 1a2b3c4d")
    assert again != token
    assert list(api.tokens) == ["Home Assistant 1a2b3c4d"]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"token_routes": False}, 404),  # a firmware before 6.0.0-beta.16
        ({"password": None}, 409),  # the admin password is off
        ({"token_cap": 0}, 507),  # all tokens of the device in use
    ],
)
async def test_token_request_refusals_carry_their_status(
    hass: HomeAssistant, aioclient_mock: Any, change: dict[str, Any], status: int,
) -> None:
    """Every refusal but a wrong password is told apart by its status."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    for name, value in change.items():
        setattr(api, name, value)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    with pytest.raises(MeatPiApiError) as refused:
        await client.async_create_token(PASSWORD, "Home Assistant 1a2b3c4d")

    assert refused.value.status == status
    assert not isinstance(refused.value, MeatPiApiAuthError)
    assert PASSWORD not in str(refused.value)


async def test_token_request_with_a_wrong_password_and_an_odd_answer(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """A wrong password is an auth error; an answer without a token is an error."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    session = async_get_clientsession(hass)

    with pytest.raises(MeatPiApiAuthError):
        await MeatPiApiClient(session, BASE_URL).async_create_token("wrong", "HA")
    assert api.tokens == {}

    for body in ('{"name": "HA"}', "not json", '{"token": ""}', '{"token": 5}'):
        aioclient_mock.clear_requests()
        aioclient_mock.post("http://odd.local/api/auth/token", text=body)
        with pytest.raises(MeatPiApiError, match="no token"):
            await MeatPiApiClient(session, "http://odd.local").async_create_token(
                PASSWORD, "HA",
            )


async def test_token_is_given_back_by_itself(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """A token can revoke itself, by name."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    api.password = PASSWORD
    api.tokens["Home Assistant 1a2b3c4d"] = TOKEN
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL, token=TOKEN)

    await client.async_revoke_token("Home Assistant 1a2b3c4d")

    assert api.tokens == {}
    assert api.authorization_of("DELETE", "/api/auth/token") == [_bearer(TOKEN)]
    with pytest.raises(MeatPiApiAuthError):  # the token is gone with it
        await client.async_revoke_token("Home Assistant 1a2b3c4d")


async def test_the_question_whether_a_device_wants_a_password(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """One request without a secret: 401 yes, an answer no, silence unknown."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL])
    client = MeatPiApiClient(async_get_clientsession(hass), BASE_URL)

    assert await client.async_auth_required() is False
    api.password = PASSWORD
    assert await client.async_auth_required() is True
    api.password = None
    api.mode = "error"  # an odd answer is still an answer
    assert await client.async_auth_required() is False
    api.mode = "offline"
    assert await client.async_auth_required() is None
    assert api.authorization_of("GET", "/api/status") == [None, None, None, None]


# ---- an entry without a token: the device asks ---------------------------------


async def test_device_that_asks_starts_reauth_and_is_not_called_unreachable(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The report's state: the device answers, with 401. The user is asked."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None
    runtime = sim.entry.runtime_data

    assert len(_reauth_flows(hass, sim)) == 1
    assert runtime.auth_required
    assert not runtime.probe_successful
    # Not "the device cannot be reached": it answered.
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"webhook_registration_failed_{sim.entry.entry_id}",
        )
        is None
    )
    # One registration request, not three attempts with a backoff.
    assert _api(sim).count("POST", "/api/webhook") == 1
    assert runtime.registration_failed
    assert not sim.firmware.enabled


async def test_nothing_goes_on_asking_a_device_that_refuses(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """No registration is tried while the device waits for its password."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None
    asked = len(_api(sim).calls)

    assert await _async_register_webhook_on_device(hass, sim.entry) is False

    assert len(_api(sim).calls) == asked
    assert len(_reauth_flows(hass, sim)) == 1  # still the one flow


async def test_reauth_exchanges_the_password_for_a_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The password is typed once; the entry keeps the token, never the password."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None
    flow = _reauth_flows(hass, sim)[0]
    assert flow["step_id"] == "reauth_confirm"

    wrong = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: "not-the-password"},
    )
    assert wrong["type"] == FlowResultType.FORM
    assert wrong["errors"] == {"base": "invalid_auth"}
    assert CONF_TOKEN not in sim.entry.data

    seen_before = len(_api(sim).auth_seen)
    done = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "reauth_successful"
    name = await async_device_token_name(hass)
    assert re.fullmatch(r"Home Assistant [0-9a-f]{8}", name)
    token = _api(sim).tokens[name]
    assert sim.entry.data[CONF_TOKEN] == token
    assert PASSWORD not in repr(dict(sim.entry.data))
    assert CONF_PASSWORD not in sim.entry.data

    # The entry was reloaded with the token: the device is a V6 device with
    # its components again, it is registered, and nobody asks any more.
    runtime = sim.entry.runtime_data
    assert runtime.capabilities.has_component("data_logger")
    assert not runtime.auth_required
    assert sim.firmware.enabled
    assert _reauth_flows(hass, sim) == []
    after = _api(sim).auth_seen[seen_before:]
    assert after[0] == ("POST", "/api/auth/token", _bearer(PASSWORD))
    assert {header for _, _, header in after[1:]} == {_bearer(token)}
    assert len(after) > 3


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"mode": "offline"}, "cannot_connect"),
        ({"token_routes": False}, "firmware_too_old"),
        ({"token_cap": 0}, "tokens_full"),
        ({"mode": "error"}, "unknown"),
    ],
)
async def test_reauth_says_why_no_token_was_given(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    change: dict[str, Any],
    error: str,
) -> None:
    """Each refusal has its own message, and the form stays open."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None
    flow = _reauth_flows(hass, sim)[0]
    for name, value in change.items():
        setattr(_api(sim), name, value)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD},
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": error}
    assert CONF_TOKEN not in sim.entry.data


async def test_reauth_with_the_password_switched_off_drops_the_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The device says its password is off: nothing to keep, nothing to ask."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).change_password("another-password")  # the stored token dies
    await _async_request_capability_probe(hass, sim.entry)
    await hass.async_block_till_done()
    flow = _reauth_flows(hass, sim)[0]
    _api(sim).password = None  # ... and then the user switched it off

    done = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: "whatever"},
    )
    await hass.async_block_till_done()

    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "reauth_successful"
    assert CONF_TOKEN not in sim.entry.data
    assert sim.entry.runtime_data.capabilities.has_http_api


async def test_device_that_answers_again_closes_the_question(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The password was switched off on the device: the next probe heals it."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None
    assert len(_reauth_flows(hass, sim)) == 1
    _api(sim).password = None

    await _async_request_capability_probe(hass, sim.entry)
    await hass.async_block_till_done()

    runtime = sim.entry.runtime_data
    assert not runtime.auth_required
    assert runtime.probe_successful
    assert runtime.capabilities.has_http_api
    assert _reauth_flows(hass, sim) == []
    assert sim.firmware.enabled  # the registration that had waited


# ---- an entry with a token ------------------------------------------------------


async def test_every_request_to_the_device_carries_the_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Probe, registration and a command: all with the token, nobody is asked."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.wican_pro_sim_restart"}, blocking=True,
    )

    api = _api(sim)
    assert sim.entry.runtime_data.capabilities.has_component("data_logger")
    assert sim.firmware.enabled
    assert api.restart_calls == 1
    assert {route for _, route, _ in api.auth_seen} >= {
        "/api/status", "/api/settings", "/api/webhook", "/api/restart",
    }
    assert {header for _, _, header in api.auth_seen} == {_bearer(TOKEN)}
    assert _reauth_flows(hass, sim) == []
    assert not sim.entry.runtime_data.auth_required


async def test_refused_token_keeps_the_capabilities_and_asks(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The password was changed on the device: the token is dead, not the device."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).change_password("another-password")

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.wican_pro_sim_restart"},
            blocking=True,
        )
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_auth_required"
    assert len(_reauth_flows(hass, sim)) == 1
    runtime = sim.entry.runtime_data
    assert runtime.auth_required
    # A probe that is refused must not take the control entities away.
    await _async_request_capability_probe(hass, sim.entry)
    await hass.async_block_till_done()
    assert runtime.capabilities.has_component("data_logger")
    assert runtime.capabilities != LEGACY_CAPABILITIES
    assert hass.states.get("button.wican_pro_sim_restart") is not None


async def test_refused_catch_up_asks_for_the_password(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The history catch-up of a device whose token died says so and asks."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).export_supported = True
    _api(sim).change_password("another-password")

    result = await async_sync_history(hass, sim.entry)
    await hass.async_block_till_done()

    assert not result.ran
    assert any("fetch failed" in error for error in result.errors)
    assert len(_reauth_flows(hass, sim)) == 1
    assert sim.entry.runtime_data.auth_required


async def test_refused_gps_track_asks_for_the_password(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The save_gpx service of a device whose token died says what is wrong."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    await sim.push_and_settle({**sim.status(), **sim.pids({"SOC": 71})})
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), sim.entry.entry_id)
    _api(sim).gpx_documents = ["<gpx></gpx>"]
    _api(sim).change_password("another-password")

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SAVE_GPX,
            {"device_id": devices[0].id},
            blocking=True,
            return_response=True,
        )
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_auth_required"
    assert len(_reauth_flows(hass, sim)) == 1


async def test_firmware_upload_carries_the_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The upload is a request to the device like any other."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    entity = MeatPiUpdateEntity(sim.entry)
    entity.hass = hass

    await entity._upload_firmware_to_device(  # noqa: SLF001
        b"firmware", "wican-fw_obd_pro_v600p.bin",
    )

    assert _api(sim).authorization_of("POST", "/api/ota/upload") == [_bearer(TOKEN)]
    assert _api(sim).count("POST", "/upload/ota.bin") == 0


async def test_refused_firmware_upload_asks_and_does_not_fall_back(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A 401 is not "no such route": the legacy route is not tried."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).change_password("another-password")
    entity = MeatPiUpdateEntity(sim.entry)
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

    assert refused.value.translation_key == "device_auth_required"
    assert _api(sim).count("POST", "/api/ota/upload") == 1
    assert _api(sim).count("POST", "/upload/ota.bin") == 0
    assert len(_reauth_flows(hass, sim)) == 1


async def test_refused_legacy_upload_asks_too(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The legacy route stops at a 401 as well: its second form is not tried."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    entity = MeatPiUpdateEntity(sim.entry)
    entity.hass = hass
    _api(sim).ota_drop_v6 = True  # the V6 upload breaks off: the legacy route is next
    _api(sim).change_password("another-password")

    with pytest.raises(HomeAssistantError, match="admin password"):
        await entity._upload_firmware_to_device(  # noqa: SLF001
            b"firmware", "fw.bin",
        )
    await hass.async_block_till_done()

    assert _api(sim).count("POST", "/api/ota/upload") == 1
    assert _api(sim).count("POST", "/upload/ota.bin") == 1
    assert len(_reauth_flows(hass, sim)) == 1


async def test_removed_entry_releases_with_the_token_and_gives_it_back(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Removal: the webhook is cleared with the token, then the token is revoked."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    assert sim.firmware.enabled

    await hass.config_entries.async_remove(sim.entry.entry_id)
    await hass.async_block_till_done()

    api = _api(sim)
    assert not sim.firmware.enabled
    assert api.authorization_of("GET", "/api/webhook") == [_bearer(TOKEN)]
    assert api.authorization_of("DELETE", "/api/webhook") == [_bearer(TOKEN)]
    assert api.authorization_of("DELETE", "/api/auth/token") == [_bearer(TOKEN)]
    assert api.tokens == {}


async def test_removed_entry_without_a_token_asks_nothing_about_tokens(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """An open device: the removal is what it always was."""
    sim = await _device(hass, hass_client, aioclient_mock, password=None)
    assert sim.entry is not None

    await hass.config_entries.async_remove(sim.entry.entry_id)
    await hass.async_block_till_done()

    api = _api(sim)
    assert not sim.firmware.enabled
    assert api.count("DELETE", "/api/auth/token") == 0
    assert {header for _, _, header in api.auth_seen} == {None}


async def test_removed_entry_whose_token_the_device_no_longer_knows(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The token's return is best effort: a device that says no ends it."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).tokens.clear()  # revoked on the device meanwhile
    _api(sim).password = None  # ... and the password switched off: 404 for the name

    await hass.config_entries.async_remove(sim.entry.entry_id)
    await hass.async_block_till_done()

    assert _api(sim).count("DELETE", "/api/auth/token") == 1
    assert not sim.firmware.enabled


async def test_removed_entry_whose_device_is_away_keeps_its_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Every address is asked once, none answers, nothing is raised."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    _api(sim).mode = "offline"

    await hass.config_entries.async_remove(sim.entry.entry_id)
    await hass.async_block_till_done()

    assert _api(sim).count("DELETE", "/api/auth/token") == 2  # the IP, the name
    assert _api(sim).tokens != {}


async def test_token_return_gives_up_on_a_device_that_hangs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The removal's goodbye has one time limit for all addresses together."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WiCAN that hangs",
        data={
            CONF_WEBHOOK_ID: "hook",
            "host": "http://192.168.1.50",
            CONF_TOKEN: TOKEN,
        },
    )

    async def _hang(self: MeatPiApiClient, name: str) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr("custom_components.wican.WEBHOOK_RELEASE_TIMEOUT", 0.01)
    with patch.object(MeatPiApiClient, "async_revoke_token", _hang):
        assert await _async_revoke_device_token(hass, entry) is False


async def test_probe_refused_after_an_unload_changes_nothing(
    hass: HomeAssistant,
) -> None:
    """The entry was unloaded while the probe was on its way: nobody is asked."""
    entry = MagicMock(spec=["entry_id", "title", "data", "async_start_reauth"])

    _probe_refused(hass, entry)

    entry.async_start_reauth.assert_not_called()


async def test_the_token_goes_to_the_device_only(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The session is shared with the GitHub requests: they carry no token."""
    aioclient_mock.get(
        re.compile(r"^https://(api\.github\.com|raw\.githubusercontent\.com)/"),
        json=[],
    )
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None
    await sim.entry.runtime_data.github_coordinator.async_refresh()
    await hass.async_block_till_done()

    device_hosts = {sim.ip, sim.hostname}
    outside = [call for call in aioclient_mock.mock_calls if call[1].host not in device_hosts]
    inside = [call for call in aioclient_mock.mock_calls if call[1].host in device_hosts]
    assert outside, "a request to GitHub was made"
    assert all("Authorization" not in (call[3] or {}) for call in outside)
    assert inside
    # One request to the device carries nothing: the question about its
    # certificate (firmware 6.0.0-beta.18), asked before any secret is sent.
    questions = [call for call in inside if call[1].path == "/api/auth/state"]
    assert questions
    assert all("Authorization" not in (call[3] or {}) for call in questions)
    assert all(
        (call[3] or {}).get("Authorization") == _bearer(TOKEN)
        for call in inside
        if call not in questions
    )


async def test_diagnostics_show_the_state_and_never_the_token(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A support dump says whether a token is held, not what it is."""
    sim = await _device(hass, hass_client, aioclient_mock, holds_token=True)
    assert sim.entry is not None

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)

    assert diagnostics["entry"]["data"][CONF_TOKEN] == "**REDACTED**"
    assert diagnostics["auth"] == {"token_stored": True, "auth_required": False}
    assert TOKEN not in repr(diagnostics)


async def test_diagnostics_show_a_device_that_asks(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The state the report was about is one line in a support dump."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert sim.entry is not None

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)

    assert diagnostics["auth"] == {"token_stored": False, "auth_required": True}
    assert CONF_TOKEN not in diagnostics["entry"]["data"]


# ---- adding a device that asks ---------------------------------------------------


@pytest.mark.real_auth_preflight
async def test_user_flow_asks_for_the_password_of_a_device_that_wants_one(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The entry is created with a token: the device is usable from the start."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )

    asked = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname, "host": sim.ip},
    )
    assert asked["type"] == FlowResultType.FORM
    assert asked["step_id"] == "auth"
    assert _api(sim).authorization_of("GET", "/api/status") == [None]

    wrong = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "not-the-password"},
    )
    assert wrong["type"] == FlowResultType.FORM
    assert wrong["errors"] == {"base": "invalid_auth"}

    created = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    token = _api(sim).tokens[await async_device_token_name(hass)]
    assert created["data"][CONF_TOKEN] == token
    assert CONF_PASSWORD not in created["data"]
    assert PASSWORD not in repr(created["data"])
    assert created["description_placeholders"]["webhook_url"] == created["data"]["webhook_url"]
    # The entry that was set up from it registered and probed with the token.
    assert sim.firmware.enabled
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


@pytest.mark.real_auth_preflight
@pytest.mark.parametrize("state", ["open", "offline"])
async def test_user_flow_adds_an_open_or_a_silent_device_as_before(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any, state: str,
) -> None:
    """No password step for a device that does not ask, or does not answer."""
    sim = await _device(hass, hass_client, aioclient_mock, password=None, setup=False)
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
    assert CONF_TOKEN not in created["data"]


@pytest.mark.real_auth_preflight
async def test_user_flow_password_switched_off_meanwhile(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The device stopped asking between the question and the answer: no token."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER},
    )
    asked = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mdns": sim.hostname},
    )
    assert asked["step_id"] == "auth"
    _api(sim).password = None

    created = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TOKEN not in created["data"]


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


@pytest.mark.real_auth_preflight
async def test_discovered_device_that_wants_a_password(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The confirm step is followed by the password step."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    with patch("homeassistant.components.onboarding.async_is_onboarded", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_discovery(sim),
        )
        assert result["step_id"] == "zeroconf_confirm"
        asked = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert asked["type"] == FlowResultType.FORM
        assert asked["step_id"] == "auth"
        assert asked["description_placeholders"] == {"name": sim.hostname}

        created = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: PASSWORD},
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_TOKEN] == _api(sim).tokens[await async_device_token_name(hass)]
    assert created["data"]["mac"] == sim.mac
    assert sim.firmware.enabled


@pytest.mark.real_auth_preflight
async def test_discovered_during_onboarding_is_added_without_a_question(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Nobody can type a password during onboarding: reauth asks afterwards."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    with patch("homeassistant.components.onboarding.async_is_onboarded", return_value=False):
        created = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_discovery(sim),
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TOKEN not in created["data"]
    # no question while the device was added, the setup's own 401 asks
    assert _api(sim).count("POST", "/api/auth/token") == 0
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [config_entries.SOURCE_REAUTH]


async def test_the_question_never_fails_the_adding_of_a_device(
    hass: HomeAssistant, aioclient_mock: Any,
) -> None:
    """Whatever goes wrong while asking, the answer is "no password"."""
    api = SimulatedDeviceApi(aioclient_mock, [BASE_URL, "http://second.local"])
    api.password = PASSWORD
    api.unreachable_hosts.add("wican_auth.local")
    # the first address is silent, the second one answers
    assert await _async_device_wants_password(hass, [BASE_URL, "http://second.local"]) is True
    assert await _async_device_wants_password(hass, []) is False
    with patch.object(MeatPiApiClient, "async_auth_required", side_effect=RuntimeError("odd")):
        assert await _async_device_wants_password(hass, [BASE_URL]) is False
