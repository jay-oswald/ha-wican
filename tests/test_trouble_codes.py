"""Trouble codes: the car's diagnostic trouble codes as firmware 6 reads them.

The device scans the car by itself (``dtc_scan_period_min``) and keeps the
last scan as a report (``GET /api/autopid/dtc``); ``POST
/api/autopid/dtc/scan`` starts a scan now. Before this, Home Assistant knew
nothing of it.

What is held here:

- the device's answer read defensively: any field missing, ``valid:
  false`` (no scan finished since the device started) is not "no codes",
  descriptions from the code databases on the device, bounds;
- the capability probe asks for the route on a device with the autopid
  component only, and a firmware without it gets nothing;
- the Trouble codes sensor: the number of codes, the codes with their
  descriptions in the attributes (at most DTC_MAX_CODES), unavailable while
  the device is away, as its readings are;
- the report is read at a push only (never a sleeping device woken for
  it), at most once every DTC_REFRESH_SECONDS, soon after the device comes
  back, and every DTC_SCAN_FOLLOW_SECONDS while a scan runs; a device that
  does not answer is not asked again at the next push;
- the Scan trouble codes button and the device's refusals;
- the ``wican_dtc`` event: once for each code that is new, none for the
  codes there are at the first report, and none of it on a device whose
  firmware has no trouble codes. Clearing codes is never asked for.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.wican.api import MeatPiApiClient
from custom_components.wican.const import (
    DTC_MAX_CODES,
    DTC_REFRESH_SECONDS,
    DTC_SCAN_FOLLOW_MAX,
    DTC_SCAN_FOLLOW_SECONDS,
    EVENT_DTC,
)
from custom_components.wican.diagnostics import async_get_config_entry_diagnostics
from custom_components.wican.dtc import DtcReport, TroubleCode, parse_dtc_answer
from custom_components.wican.exceptions import MeatPiApiAuthError
from tests.device_sim import V6_COMPONENTS_FULL, MeatPiDeviceSimulator

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

SENSOR = "sensor.wican_pro_sim_trouble_codes"
BUTTON = "button.wican_pro_sim_scan_trouble_codes"
BASE = "http://192.168.1.102"
DTC = "/api/autopid/dtc"
SCAN = "/api/autopid/dtc/scan"
CLEAR = "/api/autopid/dtc/clear"
SCAN_TS = 1797000000  # 2026-12-11

# The owner's unit, no scan finished yet (firmware 6.0.0-beta.19).
NO_SCAN_YET = {
    "enabled": True,
    "allow_clear": False,
    "scanning": False,
    "path": "obd",
    "report": {
        "valid": False, "ts": 0, "mil": False, "mil_count": 0, "ecus": 0,
        "protocol": "obd", "j1939": False, "stored": [], "pending": [],
        "permanent": [], "new": [], "sources": [], "items": [],
    },
}


def _answer(
    items: list[dict[str, Any]],
    *,
    desc: dict[str, str] | None = None,
    scanning: bool = False,
    valid: bool = True,
) -> dict[str, Any]:
    """A report the device gives after a scan."""
    report: dict[str, Any] = {
        "valid": valid,
        "ts": SCAN_TS if valid else 0,
        "mil": any(item.get("kind") == "stored" for item in items),
        "mil_count": 0,
        "ecus": 2,
        "protocol": "obd",
        "j1939": False,
        "items": items,
    }
    if desc is not None:
        report["desc"] = desc
    return {"enabled": True, "allow_clear": False, "scanning": scanning,
            "path": "obd", "report": report}


P0420 = {"code": "P0420", "kind": "stored", "ecu": "7E8", "oc": 1}
P0171 = {"code": "P0171", "kind": "pending", "ecu": "7E8"}
U0100 = {"code": "U0100", "kind": "stored", "ecu": "7E9"}
DESC = {"P0420": "Catalyst System Efficiency Below Threshold Bank 1"}


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse probe stub: run the REAL API client."""
    return


async def _device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    *,
    answer: dict[str, Any] | None = None,
    supported: bool = True,
    components: tuple[str, ...] = V6_COMPONENTS_FULL,
    setup: bool = True,
) -> MeatPiDeviceSimulator:
    """A WiCAN PRO whose firmware reads trouble codes (or does not)."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock, components=components)
    api.dtc_supported = supported
    api.dtc_answer = answer if answer is not None else NO_SCAN_YET
    aioclient_mock.get(
        "https://api.github.com/repos/meatpiHQ/wican-fw/releases", json=[],
    )
    if setup:
        await sim.async_setup()
    return sim


def _events(hass: HomeAssistant) -> list[Event]:
    events: list[Event] = []

    @callback
    def _listener(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_DTC, _listener)
    return events


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


# ---- the device's answer ---------------------------------------------------------


def test_no_scan_yet_is_not_no_codes() -> None:
    """The owner's unit before its first scan: valid false, nothing known."""
    report = parse_dtc_answer(NO_SCAN_YET)
    assert report is not None
    assert not report.valid
    assert report.enabled is True
    assert report.scanned_at is None  # ts 0
    assert report.codes == ()
    assert report.mil is False


def test_a_scan_that_found_no_car_says_why() -> None:
    """The device's reason travels with the report; a long or odd one does not."""
    answer = {**NO_SCAN_YET, "report": {**NO_SCAN_YET["report"], "error": "no ECU response (ignition on?)"}}
    report = parse_dtc_answer(answer)
    assert report is not None
    assert not report.valid
    assert report.error == "no ECU response (ignition on?)"
    assert parse_dtc_answer(NO_SCAN_YET).error is None
    too_long = {**NO_SCAN_YET, "report": {**NO_SCAN_YET["report"], "error": "x" * 200}}
    assert parse_dtc_answer(too_long).error is None


def test_a_report_with_codes_and_descriptions() -> None:
    """Each code once per kind and control unit; the count is of distinct codes."""
    report = parse_dtc_answer(
        _answer(
            [P0420, P0420, {**P0420, "kind": "permanent"}, P0171, {"code": "U0100", "sa": 0}],
            desc=DESC,
        ),
    )
    assert report is not None
    assert report.valid
    assert report.scanned_at == datetime.fromtimestamp(SCAN_TS, UTC)
    assert report.ecus == 2
    assert report.mil is True
    assert [code.key for code in report.codes] == [
        ("P0420", "stored", "7E8"),
        ("P0420", "permanent", "7E8"),
        ("P0171", "pending", "7E8"),
        ("U0100", None, "SA 0"),
    ]
    assert report.codes[0].description == DESC["P0420"]
    assert report.codes[2].description is None  # no database hit
    assert report.count == 3


def test_every_field_may_be_missing() -> None:
    """An answer without a report, a report without its fields: nothing breaks."""
    assert parse_dtc_answer({}) == DtcReport()
    assert parse_dtc_answer({"report": None}) == DtcReport()
    assert parse_dtc_answer({"report": {"valid": True}}) == DtcReport(valid=True)
    assert parse_dtc_answer(None) is None
    assert parse_dtc_answer(["P0420"]) is None
    assert parse_dtc_answer("<html>") is None


def test_what_a_glitching_device_claims_is_not_taken() -> None:
    """Odd types, an absurd time, huge texts, codes that are no codes."""
    report = parse_dtc_answer(
        {
            "enabled": "yes",
            "scanning": 1,
            "report": {
                "valid": "true",  # only a real true is valid
                "ts": 99_999_999_999,
                "mil": "on",
                "ecus": -3,
                "items": [
                    None, 42, {"code": ""}, {"code": "X" * 500}, {"code": {"a": 1}},
                    {"code": "P0300", "kind": 7, "ecu": ["7E8"], "sa": 900},
                ],
                "desc": {"P0300": "y" * 10_000, "P0301": 5},
            },
        },
    )
    assert report is not None
    assert report.enabled is None
    assert not report.scanning
    assert not report.valid
    assert report.scanned_at is None
    assert report.mil is None
    assert report.ecus is None
    assert report.codes == (TroubleCode("P0300"),)  # a description that long is none


def test_the_arrays_by_kind_when_there_are_no_items() -> None:
    """A report with `stored`/`pending`/`permanent` only still lists its codes."""
    report = parse_dtc_answer(
        {"report": {"valid": True, "stored": ["P0420"], "pending": [{"code": "P0171"}]}},
    )
    assert report is not None
    assert [code.key for code in report.codes] == [
        ("P0420", "stored", None),
        ("P0171", "pending", None),
    ]


# ---- the API client and the probe -----------------------------------------------


async def test_the_probe_finds_the_trouble_codes(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A firmware with the route says so; an older one (404) does not."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    capabilities = await client.async_probe()
    assert capabilities is not None
    assert capabilities.trouble_codes

    sim.api.dtc_supported = False
    capabilities = await client.async_probe()
    assert capabilities is not None
    assert capabilities.has_http_api
    assert not capabilities.trouble_codes


async def test_the_probe_asks_only_a_device_with_autopid(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """No autopid component: one request less, nothing found."""
    sim = await _device(
        hass, hass_client, aioclient_mock, setup=False,
        components=("wifi_manager", "rtc_manager"),
    )
    capabilities = await MeatPiApiClient(async_get_clientsession(hass), BASE).async_probe()

    assert capabilities is not None
    assert not capabilities.trouble_codes
    assert sim.api.count("GET", DTC) == 0


async def test_the_probe_when_the_question_goes_wrong(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Lost over that request: unreachable. A 401: raised. An error: none."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    sim.api.dtc_fault = "offline"
    assert await client.async_probe() is None

    sim.api.dtc_fault = "auth"
    with pytest.raises(MeatPiApiAuthError):
        await client.async_probe()

    sim.api.dtc_fault = "error"
    capabilities = await client.async_probe()
    assert capabilities is not None
    assert not capabilities.trouble_codes


async def test_the_requests_on_the_wire(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The report as the device gives it, and a scan started."""
    sim = await _device(
        hass, hass_client, aioclient_mock, setup=False, answer=_answer([P0420]),
    )
    client = MeatPiApiClient(async_get_clientsession(hass), BASE)

    assert await client.async_get_dtc() == _answer([P0420])
    await client.async_start_dtc_scan()
    assert sim.api.dtc_scans == 1


# ---- the entities: only on a firmware that has trouble codes ----------------------


async def test_no_trouble_code_entities_without_the_route(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """V6 without the route (an older firmware 6): no sensor, no button, no request."""
    sim = await _device(hass, hass_client, aioclient_mock, supported=False)
    await sim.push_and_settle(sim.status())

    assert hass.states.get(SENSOR) is None
    assert hass.states.get(BUTTON) is None
    assert sim.api.count("GET", DTC) == 1  # the probe's question only


async def test_no_trouble_code_entities_on_legacy_firmware(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A device before firmware 6 is never asked."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False)
    sim.api.api_level = 0
    await sim.async_setup()
    await sim.push_and_settle(sim.status())

    assert hass.states.get(SENSOR) is None
    assert hass.states.get(BUTTON) is None
    assert sim.api.count("GET", DTC) == 0


async def test_the_sensor_before_the_first_scan(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The probe finds the route: sensor and button; unknown until a scan finished."""
    sim = await _device(hass, hass_client, aioclient_mock)
    assert hass.states.get(BUTTON) is not None
    assert hass.states.get(SENSOR).state == "unknown"

    await sim.push_and_settle(sim.status())
    state = hass.states.get(SENSOR)
    assert state.state == "unknown"
    assert state.attributes["enabled"] is True
    assert state.attributes["codes"] == []
    assert state.attributes["last_scan"] is None
    assert sim.api.count("POST", CLEAR) == 0


async def test_the_sensor_shows_the_codes(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The count of distinct codes; the codes with their descriptions."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        answer=_answer([P0420, {**P0420, "kind": "permanent"}, P0171], desc=DESC),
    )
    await sim.push_and_settle(sim.status())

    state = hass.states.get(SENSOR)
    assert state.state == "2"
    assert state.attributes["state_class"] == "measurement"
    assert state.attributes["mil"] is True
    assert state.attributes["ecus"] == 2
    assert state.attributes["scanning"] is False
    assert state.attributes["last_error"] is None
    assert state.attributes["last_scan"] == datetime.fromtimestamp(SCAN_TS, UTC)
    assert state.attributes["codes"] == [
        {"code": "P0420", "kind": "stored", "ecu": "7E8", "description": DESC["P0420"]},
        {"code": "P0420", "kind": "permanent", "ecu": "7E8", "description": DESC["P0420"]},
        {"code": "P0171", "kind": "pending", "ecu": "7E8", "description": None},
    ]


async def test_the_codes_attribute_is_capped(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A truck with many codes: the state counts them all, the list keeps 50."""
    items = [{"code": f"P{index:04d}", "kind": "stored"} for index in range(80)]
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer(items))
    await sim.push_and_settle(sim.status())

    state = hass.states.get(SENSOR)
    assert state.state == "80"
    assert len(state.attributes["codes"]) == DTC_MAX_CODES == 50


async def test_the_sensor_follows_the_device_away(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Unavailable while the device is away, as its readings; back with a push."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    await sim.push_and_settle(sim.status())
    assert hass.states.get(SENSOR).state == "1"

    sim.go_stale()
    await sim.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "unavailable"
    assert hass.states.get(BUTTON).state == "unavailable"

    await sim.push_and_settle(sim.status())
    assert hass.states.get(SENSOR).state == "1"


async def test_the_sensor_keeps_its_value_with_the_option(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """With keep-last-values on it holds the last report while the device is away."""
    sim = await _device(hass, hass_client, aioclient_mock, setup=False, answer=_answer([P0420]))
    await sim.async_setup(options={"post_interval": 15, "keep_last_values": True})
    await sim.push_and_settle(sim.status())

    sim.go_stale()
    await sim.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "1"
    assert hass.states.get(BUTTON).state == "unavailable"


async def test_the_sensor_across_a_reload(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """What it showed before stands, though the device sleeps through the start."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    await sim.push_and_settle(sim.status())

    sim.api.mode = "offline"  # asleep at the start: no probe answers
    await sim.async_reload()

    assert not sim.entry.runtime_data.capabilities.trouble_codes
    state = hass.states.get(SENSOR)
    assert state is not None  # the entity of before, without the probe
    assert state.attributes["codes"][0]["code"] == "P0420"
    assert state.attributes["last_scan"] == datetime.fromtimestamp(SCAN_TS, UTC)
    assert state.attributes["last_error"] is None  # restored like the others


# ---- when the report is read ---------------------------------------------------------


async def test_read_at_a_push_and_not_more_often(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """At the first push; then not before DTC_REFRESH_SECONDS, and only at a push."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    probe_reads = sim.api.count("GET", DTC)

    await sim.push_and_settle(sim.status())
    assert sim.api.count("GET", DTC) == probe_reads + 1

    for _ in range(3):
        await _tick(hass, freezer, 15)
        await sim.push_and_settle(sim.status())
    assert sim.api.count("GET", DTC) == probe_reads + 1

    # time passes without a push: nothing is asked of the device
    await _tick(hass, freezer, DTC_REFRESH_SECONDS)
    assert sim.api.count("GET", DTC) == probe_reads + 1

    await sim.push_and_settle(sim.status())
    assert sim.api.count("GET", DTC) == probe_reads + 2


async def test_a_sleeping_device_is_not_asked(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The last push says it goes to sleep, or a short wake: no request."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    reads = sim.api.count("GET", DTC)

    await sim.push_and_settle(sim.sleep_status("sleeping", "delay"))
    await _tick(hass, freezer, DTC_REFRESH_SECONDS + 1)
    await sim.push_and_settle(
        sim.status(sleep_state="sleeping", sleep_cause="delay", short_wake=True),
    )
    await sim.push_and_settle(sim.status(sleep_state="awake", short_wake=True))
    assert sim.api.count("GET", DTC) == reads

    # awake again: read soon after it came back, at the next push
    await sim.push_and_settle(sim.sleep_status())
    await _tick(hass, freezer, 31)
    await sim.push_and_settle(sim.sleep_status())
    assert sim.api.count("GET", DTC) == reads + 1


async def test_soon_after_the_device_comes_back(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A push that ends a silence brings the next read forward."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    await sim.push_and_settle(sim.status())
    reads = sim.api.count("GET", DTC)

    await _tick(hass, freezer, 150)  # past the staleness threshold (120 s), not the refresh
    await sim.push_and_settle(sim.status())  # came back: read in a little while
    assert sim.api.count("GET", DTC) == reads
    await _tick(hass, freezer, 31)
    await sim.push_and_settle(sim.status())
    assert sim.api.count("GET", DTC) == reads + 1


async def test_a_device_that_does_not_answer_is_not_asked_at_every_push(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Pushing but out of reach (LTE): one try, then the usual wait."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    sim.leave_home()

    for _ in range(4):
        await sim.push_and_settle(sim.status())
        await _tick(hass, freezer, 15)
    assert sim.api.count("GET", DTC) == 1  # the probe's question only
    assert hass.states.get(SENSOR).state == "unknown"


async def test_a_device_that_asks_for_its_password(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A 401 at the read: the user is asked, the device is not asked again."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420]))
    sim.api.dtc_fault = "auth"
    await sim.push_and_settle(sim.status())

    assert sim.entry.runtime_data.auth_required
    reads = sim.api.count("GET", DTC)
    await sim.push_and_settle(sim.status())
    assert sim.api.count("GET", DTC) == reads


# ---- the scan button ------------------------------------------------------------------


async def test_the_button_starts_a_scan_and_follows_it(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The scan starts; the report is read while it runs, and once it is over."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.status())

    sim.api.dtc_answer = {**NO_SCAN_YET, "scanning": True}
    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON}, blocking=True,
    )
    assert sim.api.dtc_scans == 1
    reads = sim.api.count("GET", DTC)

    await _tick(hass, freezer, DTC_SCAN_FOLLOW_SECONDS + 1)
    assert sim.api.count("GET", DTC) == reads + 1
    assert hass.states.get(SENSOR).attributes["scanning"] is True

    sim.api.dtc_answer = _answer([P0420], desc=DESC)
    await _tick(hass, freezer, DTC_SCAN_FOLLOW_SECONDS + 1)
    assert sim.api.count("GET", DTC) == reads + 2
    state = hass.states.get(SENSOR)
    assert state.state == "1"
    assert state.attributes["scanning"] is False

    # over: no more follow-ups
    await _tick(hass, freezer, DTC_SCAN_FOLLOW_SECONDS * 3)
    assert sim.api.count("GET", DTC) == reads + 2
    assert sim.api.count("POST", CLEAR) == 0


async def test_a_scan_that_never_ends_is_followed_for_a_while(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """At most DTC_SCAN_FOLLOW_MAX follow-ups, then the usual pace."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.status())
    sim.api.dtc_answer = {**NO_SCAN_YET, "scanning": True}
    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON}, blocking=True,
    )
    reads = sim.api.count("GET", DTC)

    for _ in range(DTC_SCAN_FOLLOW_MAX + 5):
        await _tick(hass, freezer, DTC_SCAN_FOLLOW_SECONDS + 1)
        sim.coordinator._last_push = sim.coordinator.last_push + timedelta(  # noqa: SLF001
            seconds=DTC_SCAN_FOLLOW_SECONDS + 1,
        )  # the device keeps pushing
    assert sim.api.count("GET", DTC) == reads + DTC_SCAN_FOLLOW_MAX


@pytest.mark.parametrize(
    ("refusal", "key"),
    [
        ((403, "dtc_enabled is off"), "dtc_scan_disabled"),
        ((409, "another chip job runs"), "dtc_scan_busy"),
        ((500, "boom"), "api_command_failed"),
    ],
)
async def test_the_button_says_why_the_device_refused(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    refusal: tuple[int, str],
    key: str,
) -> None:
    """Trouble codes switched off, the bus busy: each in plain words."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.status())
    sim.api.dtc_scan_refusal = refusal

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            "button", "press", {"entity_id": BUTTON}, blocking=True,
        )
    assert refused.value.translation_key == key


# ---- the event for a new code -----------------------------------------------------------


async def test_a_new_code_is_announced_once(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """None for the codes of the first report; one event per new code, once."""
    events = _events(hass)
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0171]))
    device_id = dr.async_entries_for_config_entry(
        dr.async_get(hass), sim.entry.entry_id,
    )[0].id

    await sim.push_and_settle(sim.status())
    assert events == []

    async def read(answer: dict[str, Any]) -> None:
        sim.api.dtc_answer = answer
        await _tick(hass, freezer, DTC_REFRESH_SECONDS + 1)
        await sim.push_and_settle(sim.status())

    await read(_answer([P0171, P0420, U0100], desc=DESC))
    assert [event.data for event in events] == [
        {"device_id": device_id, "code": "P0420", "kind": "stored", "ecu": "7E8",
         "description": DESC["P0420"]},
        {"device_id": device_id, "code": "U0100", "kind": "stored", "ecu": "7E9",
         "description": None},
    ]

    await read(_answer([P0171, P0420, U0100], desc=DESC))
    assert len(events) == 2

    # the device restarted and has not scanned yet: nothing is new
    await read(NO_SCAN_YET)
    await read(_answer([P0171, P0420, U0100], desc=DESC))
    assert len(events) == 2

    # gone, and back: new again
    await read(_answer([P0171]))
    await read(_answer([P0171, U0100]))
    assert [event.data["code"] for event in events] == ["P0420", "U0100", "U0100"]


async def test_after_a_reload_only_what_is_new_since(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The codes the sensor showed before are not announced again."""
    events = _events(hass)
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0171]))
    await sim.push_and_settle(sim.status())

    sim.api.dtc_answer = _answer([P0171, P0420])
    await sim.async_reload()
    await sim.push_and_settle(sim.status())

    assert [event.data["code"] for event in events] == ["P0420"]


# ---- diagnostics -------------------------------------------------------------------------


async def test_the_last_report_is_in_the_diagnostics(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The device's answer as it came, and when it was read."""
    sim = await _device(hass, hass_client, aioclient_mock, answer=_answer([P0420], desc=DESC))
    await sim.push_and_settle(sim.status())

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    trouble_codes = diagnostics["trouble_codes"]
    assert trouble_codes["supported"] is True
    assert trouble_codes["report"] == _answer([P0420], desc=DESC)
    assert trouble_codes["fetched_at"] is not None
