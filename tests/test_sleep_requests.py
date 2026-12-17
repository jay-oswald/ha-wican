"""Sleep requests: keep a device awake, put it to sleep, know when it sleeps.

Firmware 6.0.0-beta.17 takes three requests (``POST`` and ``DELETE
/api/sleep/keep_awake``, ``POST /api/sleep/now``), says in every push what
it is about to do about sleep, and sends one last push when it goes to
sleep. Before it, Home Assistant could do nothing about a device's sleep
and read a sleep from minutes of silence.

What is held here:

- what the pushes say is kept across pushes (``updated_sleep``), and the
  Sleep state sensor shows it: awake, counting down, asleep. A device that
  says it goes to sleep is away at once, at info level, without an error;
- the Keep awake switch and the ``keep_awake`` action hold a short lease on
  the device and renew it; it is an intent, kept while the device is away
  and set again when the device pushes;
- the Sleep now button and the ``sleep`` action, with the device's refusals
  in plain words;
- none of it on a firmware that does not have the requests.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache,
)
import voluptuous as vol

from custom_components.wican import _async_request_capability_probe
from custom_components.wican.api import MeatPiApiClient
from custom_components.wican.const import (
    DOMAIN,
    KEEP_AWAKE_LEASE_SECONDS,
    KEEP_AWAKE_RENEW_SECONDS,
    SERVICE_KEEP_AWAKE,
    SERVICE_SLEEP,
    SIGNAL_CAPABILITIES_UPDATED,
    SLEEP_REQUEST_BY,
    WICAN_DATA_UPDATE_INTERVAL,
)
from custom_components.wican.exceptions import (
    MeatPiApiAuthError,
    MeatPiApiConnectionError,
    MeatPiApiError,
)
from custom_components.wican.sleep import (
    DeviceSleep,
    sleep_request_error,
    sleep_state,
    updated_sleep,
)
from tests.device_sim import V6_COMPONENTS_FULL, MeatPiDeviceSimulator

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

SLEEP_COMPONENTS = (*V6_COMPONENTS_FULL, "sleep_manager")
SENSOR = "sensor.wican_pro_sim_sleep_state"
SWITCH = "switch.wican_pro_sim_keep_awake"
BUTTON = "button.wican_pro_sim_sleep_now"
CONNECTED = "binary_sensor.wican_pro_sim_connected"
BASE = "http://192.168.1.102"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse probe stub: run the REAL API client."""
    return


async def _device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    *,
    requests: bool = True,
    setup: bool = True,
) -> MeatPiDeviceSimulator:
    """A WiCAN PRO whose firmware takes sleep requests (or does not)."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock, components=SLEEP_COMPONENTS)
    api.sleep_requests = requests
    # The firmware update entity asks GitHub at every setup.
    aioclient_mock.get(
        "https://api.github.com/repos/meatpiHQ/wican-fw/releases", json=[],
    )
    if setup:
        await sim.async_setup()
    return sim


def _ha_device_id(hass: HomeAssistant, entry_id: str) -> str:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    assert devices, "the entry has a device"
    return devices[0].id


def _loud(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The integration's warnings and errors."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.wican")
        and record.name != "custom_components.wican.github_releases"
        and record.levelno >= logging.WARNING
    ]


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


# ---- what the pushes say -------------------------------------------------------


def test_a_firmware_without_the_keys_reports_nothing() -> None:
    """Older firmware: no sleep keys, nothing known, nothing shown."""
    sleep = updated_sleep(DeviceSleep(), {"batt_voltage": "12.6V"}, NOW)
    assert sleep == DeviceSleep()
    assert sleep_state(sleep, online=True) is None
    # not an object at all: left alone
    assert updated_sleep(sleep, None, NOW) is sleep
    assert updated_sleep(sleep, ["sleep_state"], NOW) is sleep


def test_awake_then_a_countdown_then_awake_again() -> None:
    """The countdown names its cause and its time; a recovery clears both."""
    sleep = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "none", "sleep_in_s": 0,
         "keep_awake_s": 0, "wake_after_s": 0},
        NOW,
    )
    assert sleep.reported
    assert not sleep.asleep
    assert sleep_state(sleep, online=True) == "awake"
    assert sleep.sleeps_at is None
    assert sleep.kept_awake_until is None

    # a push in `changed` mode: only what changed, and the state every time
    sleep = updated_sleep(
        sleep, {"sleep_state": "awake", "sleep_cause": "delay", "sleep_in_s": 300}, NOW,
    )
    assert sleep_state(sleep, online=True) == "countdown"
    assert sleep.cause == "delay"
    assert sleep.sleeps_at == NOW + timedelta(seconds=300)

    sleep = updated_sleep(
        sleep,
        {"sleep_state": "awake", "sleep_cause": "none", "sleep_in_s": 0},
        NOW + timedelta(seconds=60),
    )
    assert sleep_state(sleep, online=True) == "awake"
    assert sleep.sleeps_at is None


def test_the_same_moment_from_two_pushes_is_one_moment() -> None:
    """Two pushes ten seconds apart name the same entry: the first estimate stays.

    A deadline that really moved (a hold on the device, a lease) is taken.
    """
    first = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "delay", "sleep_in_s": 300,
         "keep_awake_s": 900},
        NOW,
    )
    later = updated_sleep(
        first,
        {"sleep_state": "awake", "sleep_in_s": 291, "keep_awake_s": 888},
        NOW + timedelta(seconds=10),
    )
    assert later.sleeps_at == first.sleeps_at
    assert later.kept_awake_until == first.kept_awake_until

    moved = updated_sleep(
        later, {"sleep_state": "awake", "sleep_in_s": 890}, NOW + timedelta(seconds=20),
    )
    assert moved.sleeps_at == NOW + timedelta(seconds=910)

    over = updated_sleep(
        moved, {"sleep_state": "awake", "keep_awake_s": 0}, NOW + timedelta(seconds=30),
    )
    assert over.kept_awake_until is None


def test_the_last_push_says_asleep_and_when_it_wakes() -> None:
    """Going to sleep: nothing counts any more, a lease is over, the wake time runs."""
    awake = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "request", "sleep_in_s": 3,
         "keep_awake_s": 600, "wake_after_s": 1800},
        NOW,
    )
    asleep = updated_sleep(
        awake, {"sleep_state": "sleeping", "sleep_in_s": 0}, NOW + timedelta(seconds=5),
    )
    assert asleep.asleep
    assert asleep.cause == "request"
    assert asleep.sleeps_at is None
    assert asleep.kept_awake_until is None
    assert asleep.wakes_at == NOW + timedelta(seconds=1805)
    assert sleep_state(asleep, online=False) == "asleep"

    # a second push in the same entry does not start the wake time again
    again = updated_sleep(asleep, {"sleep_state": "sleeping"}, NOW + timedelta(seconds=9))
    assert again.wakes_at == asleep.wakes_at

    # back: the first push of the new boot is a whole one
    back = updated_sleep(
        again,
        {"sleep_state": "awake", "sleep_cause": "none", "sleep_in_s": 0,
         "keep_awake_s": 0, "wake_after_s": 0},
        NOW + timedelta(seconds=1830),
    )
    assert not back.asleep
    assert back.wakes_at is None
    assert sleep_state(back, online=True) == "awake"


def test_a_sleep_without_a_wake_time_wakes_by_voltage() -> None:
    """No wake time: the device wakes by its battery voltage, at no known time."""
    asleep = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "sleeping", "sleep_cause": "delay", "wake_after_s": 0},
        NOW,
    )
    assert asleep.asleep
    assert asleep.wakes_at is None


def test_a_device_that_pushes_without_the_key_is_awake() -> None:
    """A device that said it sleeps and now pushes without the key (an older
    firmware was put on it) is awake, not asleep for good."""
    asleep = updated_sleep(DeviceSleep(), {"sleep_state": "sleeping"}, NOW)
    back = updated_sleep(asleep, {"batt_voltage": "12.6V"}, NOW + timedelta(hours=1))
    assert back.reported
    assert not back.asleep


def test_what_a_glitching_device_claims_is_not_taken() -> None:
    """A cause nobody knows, a time that is no number or years away: ignored."""
    good = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "delay", "sleep_in_s": 120},
        NOW,
    )
    odd = updated_sleep(
        good,
        {"sleep_state": "awake", "sleep_cause": "moonlight", "sleep_in_s": True,
         "keep_awake_s": "soon", "wake_after_s": 10**9},
        NOW,
    )
    assert odd.cause == "delay"
    assert odd.sleeps_at == good.sleeps_at
    assert odd.kept_awake_until is None
    assert odd.wake_after == 0
    assert updated_sleep(good, {"sleep_state": "awake", "sleep_in_s": -5}, NOW).sleeps_at == good.sleeps_at


def test_gone_quiet_without_a_word_is_not_known_to_be_asleep() -> None:
    """Out of range, a power cut, the last push lost: unknown, not asleep."""
    counting = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "delay", "sleep_in_s": 30},
        NOW,
    )
    assert sleep_state(counting, online=True) == "countdown"
    assert sleep_state(counting, online=False) is None
    assert sleep_state(counting, online=None) == "countdown"


def test_a_refusal_in_the_users_words(hass: HomeAssistant) -> None:
    """Each refusal of the device has its own message."""
    entry = MagicMock()

    def key(err: MeatPiApiError) -> str | None:
        return sleep_request_error(hass, entry, err).translation_key

    assert key(MeatPiApiError("x", status=404)) == "sleep_not_supported"
    assert key(MeatPiApiError("x", status=405)) == "sleep_not_supported"
    assert key(
        MeatPiApiError(
            "x",
            status=409,
            body='{"error":"the battery is not under the wake voltage: give wake_after_s"}',
        ),
    ) == "sleep_needs_wake_time"
    assert key(
        MeatPiApiError("x", status=409, body='{"error":"firmware is being written"}'),
    ) == "sleep_firmware_busy"
    assert key(
        MeatPiApiError("x", status=409, body='{"error":"asleep or not started"}'),
    ) == "sleep_already_asleep"
    assert key(MeatPiApiError("x", status=409)) == "sleep_already_asleep"
    assert key(MeatPiApiError("x", status=500)) == "api_command_failed"
    assert key(MeatPiApiConnectionError("away")) == "api_command_failed"
    assert key(MeatPiApiAuthError("401", status=401)) == "device_auth_required"
    entry.async_start_reauth.assert_called_once_with(hass)


# ---- the API client ------------------------------------------------------------


async def test_the_probe_finds_the_sleep_requests(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A firmware with the requests says so on GET /api/sleep; an older one does not."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    capabilities = await client.async_probe()
    assert capabilities is not None
    assert capabilities.sleep_requests

    sim.api.sleep_requests = False
    capabilities = await client.async_probe()
    assert capabilities is not None
    assert capabilities.has_component("sleep_manager")
    assert not capabilities.sleep_requests


async def test_the_probe_does_not_ask_a_device_without_a_sleep_manager(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """No sleep manager among the components: one request less, nothing found."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock)
    api.sleep_requests = True
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    capabilities = await client.async_probe()

    assert capabilities is not None
    assert not capabilities.sleep_requests
    assert api.count("GET", "/api/sleep") == 0


async def test_the_probe_when_the_sleep_question_goes_wrong(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Lost over that request: unreachable. A 401: raised. An error: no requests."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    sim.api.sleep_status_fault = "offline"
    assert await client.async_probe() is None

    sim.api.sleep_status_fault = "auth"
    with pytest.raises(MeatPiApiAuthError):
        await client.async_probe()

    sim.api.sleep_status_fault = "error"
    capabilities = await client.async_probe()
    assert capabilities is not None
    assert capabilities.has_component("sleep_manager")
    assert not capabilities.sleep_requests


async def test_the_three_requests_on_the_wire(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Keep awake, its end, sleep with and without a wake time, a refusal's reason."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    await client.async_keep_awake(600)
    assert sim.api.keep_awake_calls == [600]
    assert sim.api.keep_awake_by == SLEEP_REQUEST_BY
    assert sim.api.keep_awake_polls == [True]  # the car stays polled unless asked not to

    await client.async_keep_awake(300, poll=False)
    assert sim.api.keep_awake_calls == [600, 300]
    assert sim.api.keep_awake_polls == [True, False]

    await client.async_keep_awake_end()
    assert sim.api.keep_awake_ends == 1
    assert sim.api.keep_awake_s == 0

    await client.async_sleep()
    await client.async_sleep(1800)
    assert sim.api.sleep_calls == [
        {"by": SLEEP_REQUEST_BY},
        {"by": SLEEP_REQUEST_BY, "wake_after_s": 1800},
    ]

    sim.api.sleep_refusal = (
        409, "the battery is not under the wake voltage: give wake_after_s",
    )
    with pytest.raises(MeatPiApiError) as refused:
        await client.async_sleep()
    assert refused.value.status == 409
    assert "wake_after_s" in (refused.value.body or "")


# ---- the entities: only on a firmware that has the requests --------------------


async def test_no_sleep_entities_on_an_older_firmware(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Without the requests: no switch, no button, and no sensor without a value."""
    sim = await _device(hass, hass_client, aioclient_mock, requests=False)
    await sim.push_and_settle(sim.status())

    assert hass.states.get(SWITCH) is None
    assert hass.states.get(BUTTON) is None
    assert hass.states.get(SENSOR) is None
    assert sim.api.count("POST", "/api/sleep/keep_awake") == 0


async def test_the_switch_and_the_button_come_with_the_requests(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The probe finds the requests: Keep awake (off) and Sleep now are there.

    The sensor waits for the device's own word in a push.
    """
    sim = await _device(hass, hass_client, aioclient_mock)

    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(BUTTON) is not None
    assert hass.states.get(SENSOR) is None

    await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(SENSOR).state == "awake"
    # once, however many pushes follow
    await sim.push_and_settle(sim.sleep_status())
    assert len(hass.states.async_entity_ids("sensor")) == len(
        set(hass.states.async_entity_ids("sensor")),
    )


async def test_the_switch_comes_with_a_firmware_update_and_finds_what_is_wanted(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A firmware update brings the requests: the next probe adds the switch
    and the button, once, and the switch shows a keep-awake the action asked
    for before it was there."""
    sim = await _device(hass, hass_client, aioclient_mock, requests=False)
    assert hass.states.get(SWITCH) is None

    sim.api.sleep_requests = True
    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": _ha_device_id(hass, sim.entry.entry_id), "duration": {"minutes": 10}},
        blocking=True,
    )
    assert sim.api.keep_awake_calls == [600]

    await _async_request_capability_probe(hass, sim.entry)
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(BUTTON) is not None

    async_dispatcher_send(hass, f"{SIGNAL_CAPABILITIES_UPDATED}_{sim.entry.entry_id}")
    await hass.async_block_till_done()
    assert hass.states.async_entity_ids("switch") == [SWITCH]

    # given up without a word to the device (a sleep was asked for): a
    # renewal that comes after it asks the device for nothing
    keep_awake = sim.entry.runtime_data.keep_awake
    keep_awake.async_give_up()
    freezer.tick(timedelta(seconds=40))
    keep_awake.async_on_push()
    await keep_awake._async_renew()  # noqa: SLF001  (what a booked renewal runs)
    await hass.async_block_till_done()
    assert sim.api.keep_awake_calls == [600]
    assert sim.api.keep_awake_ends == 0
    assert hass.states.get(SWITCH).state == "off"


# ---- the Sleep state sensor, and a device that says it goes to sleep -------------


async def test_the_sensor_follows_the_pushes(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Awake, a countdown with its cause and time, kept awake, awake again."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)

    await sim.push_and_settle(sim.sleep_status())
    state = hass.states.get(SENSOR)
    assert state.state == "awake"
    assert state.attributes["cause"] == "none"
    assert state.attributes["sleeps_at"] is None

    await sim.push_and_settle(
        sim.sleep_status(cause="delay", sleep_in_s=900, keep_awake_s=900),
    )
    state = hass.states.get(SENSOR)
    assert state.state == "countdown"
    assert state.attributes["cause"] == "delay"
    assert state.attributes["sleeps_at"] == NOW + timedelta(seconds=900)
    assert state.attributes["kept_awake_until"] == NOW + timedelta(seconds=900)
    assert state.attributes["wakes_at"] is None

    await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(SENSOR).state == "awake"
    assert hass.states.get(SENSOR).attributes["sleeps_at"] is None


async def test_a_device_that_says_it_sleeps_is_away_at_once(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The last push: asleep and not connected from that push on, said once at
    info level, nothing at warning or error. The health-check keeps it away
    although the push is seconds old. The wake's first push brings it back."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(CONNECTED).state == "on"

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="custom_components.wican"):
        await sim.push(
            sim.sleep_status(cause="request", sleep_in_s=3, wake_after_s=1800),
        )
        await sim.push(sim.sleep_status("sleeping", "request", wake_after_s=1800))
        await hass.async_block_till_done()

        assert hass.states.get(CONNECTED).state == "off"
        state = hass.states.get(SENSOR)
        assert state.state == "asleep"
        assert state.attributes["cause"] == "request"
        assert state.attributes["wakes_at"] == NOW + timedelta(seconds=1800)
        assert state.attributes["sleeps_at"] is None

        # a second push in the same entry: still asleep, not said again
        await sim.push(sim.sleep_status("sleeping", "request", wake_after_s=1800))
        await hass.async_block_till_done()
        # the health-check, seconds after the push: asleep is asleep
        await sim.coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(CONNECTED).state == "off"
        assert hass.states.get(SENSOR).state == "asleep"

    said = [r.getMessage() for r in caplog.records if "went to sleep" in r.getMessage()]
    assert len(said) == 1
    assert "request" in said[0]
    assert "wakes at" in said[0]
    assert not any("is pushing again" in r.getMessage() for r in caplog.records)
    assert _loud(caplog) == []

    # a minute later (a short sleep: under the time that counts as a gap in
    # the readings, which would start a history catch-up)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="custom_components.wican"):
        freezer.tick(timedelta(seconds=60))
        await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(CONNECTED).state == "on"
    assert hass.states.get(SENSOR).state == "awake"
    assert hass.states.get(SENSOR).attributes["wakes_at"] is None
    assert any("is pushing again" in r.getMessage() for r in caplog.records)
    assert _loud(caplog) == []


async def test_a_device_that_says_it_sleeps_has_no_time_to_run_out(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The check that runs when a device's time without a push is up (pull
    request #133) is not started for a device that said it goes to sleep: it
    is away already, and the check would have nothing to find. The wake's
    first push starts it again."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status())
    allowed = int(sim.coordinator.staleness_threshold())
    assert allowed < WICAN_DATA_UPDATE_INTERVAL

    await sim.push(sim.sleep_status("sleeping", "request", wake_after_s=1800))
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == "off"
    with patch.object(
        sim.coordinator, "async_refresh", AsyncMock(),
    ) as health_check:
        await _tick(hass, freezer, allowed + 5)
    assert health_check.await_count == 0

    # awake again: found away when its time is up, not at the next
    # five-minute check
    await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(CONNECTED).state == "on"
    await _tick(hass, freezer, allowed + 5)
    assert hass.states.get(CONNECTED).state == "off"


async def test_a_sleep_by_the_battery_names_the_voltage(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No wake time: the line says the device wakes by its battery voltage."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status(cause="delay", sleep_in_s=5))

    with caplog.at_level(logging.INFO, logger="custom_components.wican"):
        await sim.push(sim.sleep_status("sleeping", "delay"))
        await hass.async_block_till_done()

    said = [r.getMessage() for r in caplog.records if "went to sleep" in r.getMessage()]
    assert said == ["WiCAN Pro Sim went to sleep (delay); it wakes by its battery voltage"]


async def test_quiet_without_a_word_is_unknown(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The device stops pushing in a countdown and never said `sleeping`:
    not connected, and the sensor does not claim that it is asleep."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status(cause="delay", sleep_in_s=30))
    assert hass.states.get(SENSOR).state == "countdown"

    sim.go_stale()
    await sim.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(CONNECTED).state == "off"
    assert hass.states.get(SENSOR).state == "unknown"


async def test_the_sensor_across_a_restart_of_home_assistant(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Asleep before the restart: asleep after it, until the device pushes.
    Awake before it: awake while the last push is fresh, unknown once it is not."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status(cause="delay", sleep_in_s=5))
    await sim.push(sim.sleep_status("sleeping", "delay"))
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "asleep"

    await sim.async_reload()
    assert not sim.coordinator.sleep.reported
    state = hass.states.get(SENSOR)
    assert state.state == "asleep"
    assert "cause" not in state.attributes

    await sim.push_and_settle(sim.sleep_status())
    assert hass.states.get(SENSOR).state == "awake"

    await sim.async_reload()
    assert hass.states.get(SENSOR).state == "awake"
    sim.go_stale()
    await sim.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "unknown"


# ---- keep awake ----------------------------------------------------------------


async def test_the_switch_holds_a_short_lease_and_renews_it(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """On: a lease of 15 min, asked for again every 5 min. Off: ended at once."""
    sim = await _device(hass, hass_client, aioclient_mock)

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(SWITCH).attributes["until"] is None
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]
    assert sim.api.keep_awake_by == SLEEP_REQUEST_BY

    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS] * 3

    # on again while it is on: the lease is asked for, no second timer
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS] * 5

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "off"
    assert sim.api.keep_awake_ends == 1

    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS * 3)
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS] * 5
    # off while it is off: nothing is sent
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert sim.api.keep_awake_ends == 1


async def test_keep_awake_is_an_intent_kept_while_the_device_is_away(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Switched on while the device is asleep: no error, it stays on, and the
    lease is set at the device's next push. A device that reports the lease
    is not asked again; one that restarted and lost it is."""
    sim = await _device(hass, hass_client, aioclient_mock)
    sim.api.mode = "offline"

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "on"
    assert sim.api.keep_awake_calls == []

    # the device wakes and pushes: no lease yet, so it is set now
    sim.api.mode = "ok"
    freezer.tick(timedelta(seconds=40))
    await sim.push_and_settle(sim.sleep_status())
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]

    # a push right behind that request (the device has not reported the
    # lease yet) is not answered with another one
    await sim.push_and_settle(sim.sleep_status(keep_awake_s=0))
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]

    # it reports the lease: nothing to do, whatever the time since
    freezer.tick(timedelta(seconds=40))
    await sim.push_and_settle(sim.sleep_status(keep_awake_s=860))
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]

    # it restarted and lost the lease: set again
    freezer.tick(timedelta(seconds=40))
    await sim.push_and_settle(sim.sleep_status(keep_awake_s=0))
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS] * 2

    # a device that says it goes to sleep is not asked for a lease
    freezer.tick(timedelta(seconds=40))
    await sim.push(sim.sleep_status("sleeping", "critical"))
    await hass.async_block_till_done()
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS] * 2
    assert hass.states.get(SWITCH).state == "on"

    # switched off while the device is away: its lease runs out by itself
    sim.api.mode = "offline"
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "off"
    assert sim.api.keep_awake_ends == 0


async def test_the_action_keeps_awake_for_a_time(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """keep_awake for 20 min: the switch is on until then, each lease no
    longer than what is left, and off by itself when the time is over."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    device_id = _ha_device_id(hass, sim.entry.entry_id)

    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": device_id, "duration": {"minutes": 20}},
        blocking=True,
    )
    state = hass.states.get(SWITCH)
    assert state.state == "on"
    assert state.attributes["until"] == (NOW + timedelta(minutes=20)).isoformat()
    assert sim.api.keep_awake_calls == [900]

    for _ in range(3):
        await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert sim.api.keep_awake_calls == [900, 900, 600, 300]
    assert hass.states.get(SWITCH).state == "on"

    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert sim.api.keep_awake_calls == [900, 900, 600, 300]
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(SWITCH).attributes["until"] is None
    assert sim.api.keep_awake_ends == 0  # the last lease ended with the time

    # shorter than a lease: one request for just that long
    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": device_id, "duration": {"seconds": 120}},
        blocking=True,
    )
    assert sim.api.keep_awake_calls[-1] == 120


async def test_keep_awake_and_a_device_that_refuses(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Going to sleep on somebody's word: left for the next push, the switch
    stays on. No such route after all: an error in plain words, said once in
    the log, the switch off. The admin password: the user is asked."""
    sim = await _device(hass, hass_client, aioclient_mock)

    sim.api.keep_awake_refusal = (409, "going to sleep")
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "on"
    # and a renewal that is refused changes nothing either
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert hass.states.get(SWITCH).state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)

    sim.api.keep_awake_refusal = None
    sim.api.sleep_requests = False  # the routes are gone (an older firmware was put on)
    for _ in range(2):
        with pytest.raises(HomeAssistantError) as refused:
            await hass.services.async_call(
                "switch", "turn_on", {"entity_id": SWITCH}, blocking=True,
            )
        assert refused.value.translation_key == "sleep_not_supported"
        assert hass.states.get(SWITCH).state == "off"
    assert len([m for m in _loud(caplog) if "has no sleep requests" in m]) == 1

    sim.api.sleep_requests = True
    sim.api.change_password("secret")
    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": SWITCH}, blocking=True,
        )
    assert refused.value.translation_key == "device_auth_required"
    assert hass.states.get(SWITCH).state == "off"
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    # switched on before the password came: a renewal that meets it gives up
    sim.api.change_password(None)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "on"
    sim.api.change_password("secret")
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert hass.states.get(SWITCH).state == "on"  # wanted still: the user is asked
    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": SWITCH}, blocking=True,
        )
    assert refused.value.translation_key == "device_auth_required"
    assert hass.states.get(SWITCH).state == "off"


async def test_the_switch_takes_up_what_was_wanted_before_a_restart(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """On before the restart: on after it, and the lease is asked for. With a
    time that ran out while Home Assistant was down: off. With time left: on
    for what is left."""
    freezer.move_to(NOW)
    mock_restore_cache(hass, [State(SWITCH, "on", {"until": None})])
    sim = await _device(hass, hass_client, aioclient_mock)
    assert hass.states.get(SWITCH).state == "on"
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]
    assert sim.api.keep_awake_polls == [True]  # a state stored before `polling` existed
    await hass.config_entries.async_unload(sim.entry.entry_id)
    await hass.async_block_till_done()
    # unloaded: nothing renews any more
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS * 2)
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]


@pytest.mark.parametrize(
    ("stored", "expected_state", "expected_calls"),
    [
        (State(SWITCH, "off", {"until": None}), "off", []),
        (State(SWITCH, "on", {"until": (NOW - timedelta(minutes=1)).isoformat()}), "off", []),
        (State(SWITCH, "on", {"until": (NOW + timedelta(minutes=4)).isoformat()}), "on", [240]),
        (State(SWITCH, "on", {"until": "not a time"}), "on", [900]),
        (State(SWITCH, "on", {"until": 5}), "on", [900]),
    ],
)
async def test_the_stored_switch_state(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
    stored: State,
    expected_state: str,
    expected_calls: list[int],
) -> None:
    """Each stored state and what the switch makes of it."""
    freezer.move_to(NOW)
    mock_restore_cache(hass, [stored])
    sim = await _device(hass, hass_client, aioclient_mock)

    assert hass.states.get(SWITCH).state == expected_state
    assert sim.api.keep_awake_calls == expected_calls


async def test_a_stored_on_that_the_device_refuses(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """On before the restart, the device asks for its password now: the
    switch is there and off, the setup is not disturbed."""
    mock_restore_cache(hass, [State(SWITCH, "on", {"until": None})])
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    await sim.async_setup()
    assert hass.states.get(SWITCH).state == "on"
    await hass.config_entries.async_unload(sim.entry.entry_id)
    await hass.async_block_till_done()

    # the routes are refused when the switch comes back
    sim.api.keep_awake_refusal = (404, "unknown route")
    mock_restore_cache(hass, [State(SWITCH, "on", {"until": None})])
    await hass.config_entries.async_setup(sim.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "off"


async def test_keep_awake_without_polling_the_car(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The action with poll off: every lease says so and the switch shows it.
    The switch itself, and the action that says nothing, ask for polling."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    device_id = _ha_device_id(hass, sim.entry.entry_id)

    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": device_id, "duration": {"hours": 1}, "poll": False},
        blocking=True,
    )
    assert sim.api.keep_awake_polls == [False]
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(SWITCH).attributes["polling"] is False
    await _tick(hass, freezer, KEEP_AWAKE_RENEW_SECONDS)
    assert sim.api.keep_awake_polls == [False, False]  # the renewal too

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).attributes["polling"] is True
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert sim.api.keep_awake_polls[-1] is True
    assert hass.states.get(SWITCH).attributes["polling"] is True

    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": device_id, "duration": {"minutes": 5}},
        blocking=True,
    )
    assert sim.api.keep_awake_polls[-1] is True


async def test_a_stored_keep_awake_without_polling_stays_so(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Awake only before the restart: awake only after it."""
    freezer.move_to(NOW)
    mock_restore_cache(hass, [State(SWITCH, "on", {"until": None, "polling": False})])
    sim = await _device(hass, hass_client, aioclient_mock)

    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(SWITCH).attributes["polling"] is False
    assert sim.api.keep_awake_polls == [False]


# ---- sleep now -----------------------------------------------------------------


async def test_the_button_puts_the_device_to_sleep(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Sleep now: one request without a wake time, and a keep-awake that Home
    Assistant holds is given up without a second request."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)

    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)

    assert sim.api.sleep_calls == [{"by": SLEEP_REQUEST_BY}]
    assert hass.states.get(SWITCH).state == "off"
    assert sim.api.keep_awake_ends == 0


async def test_the_button_says_why_the_device_refused(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Engine running: a wake time is needed, and the keep-awake stays."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    sim.api.sleep_refusal = (
        409, "the battery is not under the wake voltage: give wake_after_s",
    )

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "button", "press", {"entity_id": BUTTON}, blocking=True,
        )

    assert refused.value.translation_key == "sleep_needs_wake_time"
    assert hass.states.get(SWITCH).state == "on"


async def test_the_action_sleeps_with_a_wake_time(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """sleep with wake_after 30 min: the wake time in seconds; without: none."""
    sim = await _device(hass, hass_client, aioclient_mock)
    device_id = _ha_device_id(hass, sim.entry.entry_id)

    await hass.services.async_call(
        DOMAIN, SERVICE_SLEEP,
        {"device_id": device_id, "wake_after": {"minutes": 30}},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, SERVICE_SLEEP, {"device_id": device_id}, blocking=True,
    )

    assert sim.api.sleep_calls == [
        {"by": SLEEP_REQUEST_BY, "wake_after_s": 1800},
        {"by": SLEEP_REQUEST_BY},
    ]


async def test_the_actions_refuse_what_cannot_be(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A wake time out of range, a duration of nothing, a device that is not
    one of ours, a device without its API, firmware being written."""
    sim = await _device(hass, hass_client, aioclient_mock)
    device_id = _ha_device_id(hass, sim.entry.entry_id)

    for wake_after in ({"seconds": 5}, {"days": 8}):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN, SERVICE_SLEEP,
                {"device_id": device_id, "wake_after": wake_after},
                blocking=True,
            )
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, SERVICE_KEEP_AWAKE,
            {"device_id": device_id, "duration": {"seconds": 0}},
            blocking=True,
        )
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, SERVICE_KEEP_AWAKE, {"device_id": device_id}, blocking=True,
        )
    assert sim.api.sleep_calls == []
    assert sim.api.keep_awake_calls == []

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            DOMAIN, SERVICE_SLEEP, {"device_id": "no such device"}, blocking=True,
        )
    assert refused.value.translation_key == "device_not_found"

    sim.api.sleep_refusal = (409, "firmware is being written")
    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            DOMAIN, SERVICE_SLEEP, {"device_id": device_id}, blocking=True,
        )
    assert refused.value.translation_key == "sleep_firmware_busy"

    sim.entry.runtime_data.api = None
    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            DOMAIN, SERVICE_SLEEP, {"device_id": device_id}, blocking=True,
        )
    assert refused.value.translation_key == "api_not_available"
    # keep awake without an API: wanted, set when the probe has found the device
    await hass.services.async_call(
        DOMAIN, SERVICE_KEEP_AWAKE,
        {"device_id": device_id, "duration": {"minutes": 5}},
        blocking=True,
    )
    assert hass.states.get(SWITCH).state == "on"
    assert sim.api.keep_awake_calls == []
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert sim.api.keep_awake_ends == 0


async def test_the_actions_exist_without_a_loaded_entry(hass: HomeAssistant) -> None:
    """The actions are registered when the integration is set up, entry or not."""
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.services.has_service(DOMAIN, SERVICE_SLEEP)
    assert hass.services.has_service(DOMAIN, SERVICE_KEEP_AWAKE)
