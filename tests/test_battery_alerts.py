"""The battery alerts and the short wake of firmware 6.0.0-beta.18.

The firmware adds seven keys to the status of its pushes, next to the sleep
keys: ``short_wake``, ``battery_low``, ``battery_low_last_time``,
``battery_low_last_v``, ``battery_protect``, ``battery_protect_v`` and
``battery_protect_time``. A sleeping device wakes for seconds to send the
push that carries a new alert, and sleeps again.

What is held here:

- the six battery keys are kept across pushes like the sleep keys
  (``updated_sleep``): only what a push carries is taken, what a glitching
  device claims is not, a time of 0 is "never", and an older firmware
  reports none of them;
- the record of the last low-battery warning: a warning that was over
  before a push got through (under the level at night, out of reach, back
  by the morning) shows as a time that is new, and the 0 a device sends
  after a power cut takes no known time away;
- ``short_wake`` is in every push, like ``sleep_state``: it is read from
  each one, the last push of a short wake says ``sleeping`` and
  ``short_wake`` together, and a push without the key is no short wake;
- a short wake is not a wake: the Sleep state sensor stays asleep through
  it, until the device says that the wake has become a normal one;
- no history catch-up and no retry of the capability probe at a push of a
  short wake (the device is asleep again within seconds): the catch-up of
  a silence that such a push ended starts at the first push of a normal
  wake;
- the entities Battery low, Battery low last warned (with the reading at
  that warning), Battery protection (with the reading of its last time)
  and Battery protection last acted: they come with the keys, follow the
  pushes, and keep what the device last reported while it is asleep or out
  of reach and across a restart of Home Assistant;
- a keep-awake that Home Assistant wants is asked for at a short wake's
  push as at any other.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

from homeassistant.const import EVENT_STATE_CHANGED, EntityCategory
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    mock_restore_cache,
)

from custom_components.wican.const import KEEP_AWAKE_LEASE_SECONDS
from custom_components.wican.sleep import (
    DeviceSleep,
    says_short_wake,
    sleep_state,
    updated_sleep,
)
from tests.device_sim import V6_COMPONENTS_FULL, MeatPiDeviceSimulator

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

SLEEP_COMPONENTS = (*V6_COMPONENTS_FULL, "sleep_manager")
BATTERY_LOW = "binary_sensor.wican_pro_sim_battery_low"
PROTECTION = "binary_sensor.wican_pro_sim_battery_protection"
LAST_ACTED = "sensor.wican_pro_sim_battery_protection_last_acted"
LAST_WARNED = "sensor.wican_pro_sim_battery_low_last_warned"
SLEEP_STATE = "sensor.wican_pro_sim_sleep_state"
CONNECTED = "binary_sensor.wican_pro_sim_connected"
SWITCH = "switch.wican_pro_sim_keep_awake"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
# The last time the battery protection acted, as the device keeps it.
ACTED = NOW - timedelta(hours=3)
ACTED_S = int(ACTED.timestamp())
RECORD = {"battery_protect_v": 11.62, "battery_protect_time": ACTED_S}
# The last low-battery warning, as the device keeps it: in the night.
WARNED = NOW - timedelta(hours=9)
WARNED_S = int(WARNED.timestamp())
WARNING = {"battery_low_last_v": 11.74, "battery_low_last_time": WARNED_S}
LAST_WARNING_KEYS = ("battery_low_last_v", "battery_low_last_time")


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse probe stub: run the REAL API client."""
    return


def _whole(**differs: Any) -> dict[str, Any]:
    """The status of a whole push (the first one of a start), all at rest."""
    return {
        "sleep_state": "awake",
        "sleep_cause": "none",
        "sleep_in_s": 0,
        "keep_awake_s": 0,
        "wake_after_s": 0,
        "short_wake": False,
        "battery_low": False,
        "battery_low_last_v": 0,
        "battery_low_last_time": 0,
        "battery_protect": False,
        "battery_protect_v": 0,
        "battery_protect_time": 0,
        **differs,
    }


def _changed(**keys: Any) -> dict[str, Any]:
    """The status of a push in `changed` mode: the two keys that every push
    has, and the keys that changed."""
    return {"sleep_state": "awake", "short_wake": False, **keys}


def _without_last_warning(status: dict[str, Any]) -> dict[str, Any]:
    """The same status from a build that does not send the record of the
    last low-battery warning yet."""
    return {key: value for key, value in status.items() if key not in LAST_WARNING_KEYS}


async def _device(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> MeatPiDeviceSimulator:
    """A WiCAN PRO whose firmware takes the sleep requests."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    api = sim.attach_api(aioclient_mock, components=SLEEP_COMPONENTS)
    api.sleep_requests = True
    # The firmware update entity asks GitHub at every setup.
    aioclient_mock.get(
        "https://api.github.com/repos/meatpiHQ/wican-fw/releases", json=[],
    )
    await sim.async_setup()
    return sim


# ---- what the pushes say -------------------------------------------------------


def test_a_whole_push_carries_the_seven_keys() -> None:
    """At rest: nothing stands, the protection never acted, no warning is on
    record. And with both records."""
    rest = updated_sleep(DeviceSleep(), _whole(), NOW)
    assert rest.short_wake is False
    assert rest.battery_low is False
    assert rest.low_volts == 0
    assert rest.low_epoch == 0
    assert rest.low_time is None
    assert rest.battery_protect is False
    assert rest.protect_volts == 0
    assert rest.protect_epoch == 0
    assert rest.protect_time is None
    assert sleep_state(rest, online=True) == "awake"

    low = updated_sleep(
        DeviceSleep(),
        _whole(battery_low=True, battery_protect=True, **RECORD, **WARNING),
        NOW,
    )
    assert low.battery_low is True
    assert low.low_volts == pytest.approx(11.74)
    assert low.low_epoch == WARNED_S
    assert low.low_time == WARNED
    assert low.battery_protect is True
    assert low.protect_volts == pytest.approx(11.62)
    assert low.protect_epoch == ACTED_S
    assert low.protect_time == ACTED


def test_a_changed_push_leaves_what_it_does_not_carry() -> None:
    """A push in `changed` mode: the keys that changed, the rest as held."""
    held = updated_sleep(DeviceSleep(), _whole(battery_low=True, **RECORD), NOW)

    later = updated_sleep(
        held, _changed(battery_protect=True), NOW + timedelta(seconds=15),
    )
    assert later.battery_protect is True
    assert later.battery_low is True
    assert later.protect_time == ACTED

    # the battery is back: both alerts end, the record of the last time stays
    back = updated_sleep(
        later,
        _changed(battery_low=False, battery_protect=False),
        NOW + timedelta(hours=1),
    )
    assert back.battery_low is False
    assert back.battery_protect is False
    assert back.protect_volts == pytest.approx(11.62)
    assert back.protect_time == ACTED


def test_an_older_firmware_reports_none_of_them() -> None:
    """Firmware 6.0.0-beta.17 sends the sleep keys only; one before it, none."""
    beta17 = updated_sleep(
        DeviceSleep(),
        {"sleep_state": "awake", "sleep_cause": "none", "sleep_in_s": 0,
         "keep_awake_s": 0, "wake_after_s": 0},
        NOW,
    )
    assert beta17.reported
    assert beta17.short_wake is False
    assert beta17.battery_low is None
    assert beta17.low_volts is None
    assert beta17.low_epoch is None
    assert beta17.low_time is None
    assert beta17.battery_protect is None
    assert beta17.protect_volts is None
    assert beta17.protect_epoch is None
    assert beta17.protect_time is None
    assert sleep_state(beta17, online=True) == "awake"

    # a build of 6.0.0-beta.18 from before the record of the last warning:
    # the alerts, and no record
    early = updated_sleep(
        DeviceSleep(), _without_last_warning(_whole(battery_low=True, **RECORD)), NOW,
    )
    assert early.battery_low is True
    assert early.protect_time == ACTED
    assert early.low_volts is None
    assert early.low_epoch is None
    assert early.low_time is None

    # without the sleep keys nothing is taken, whatever else a status holds
    assert updated_sleep(
        DeviceSleep(), {"battery_low": True, **WARNING}, NOW,
    ) == DeviceSleep()


@pytest.mark.parametrize(
    "claim",
    [
        {"battery_low": 1, "battery_protect": None},
        {"battery_low": "on", "battery_protect": [True]},
        {"battery_protect_v": True},
        {"battery_protect_v": "11.6"},
        {"battery_protect_v": -0.5},
        {"battery_protect_v": 1000},
        {"battery_protect_v": float("nan")},
        {"battery_protect_v": float("inf")},
        {"battery_protect_time": True},
        {"battery_protect_time": "yesterday"},
        {"battery_protect_time": -5},
        {"battery_protect_time": 86400},
        {"battery_protect_time": int((NOW + timedelta(days=30)).timestamp())},
        {"battery_protect_time": float("nan")},
        {"battery_protect_time": 1e300},
        {"battery_low_last_v": True},
        {"battery_low_last_v": "11.7"},
        {"battery_low_last_v": -0.5},
        {"battery_low_last_v": 1000},
        {"battery_low_last_v": float("nan")},
        {"battery_low_last_v": float("inf")},
        {"battery_low_last_v": None},
        {"battery_low_last_time": True},
        {"battery_low_last_time": "last night"},
        {"battery_low_last_time": -5},
        {"battery_low_last_time": 86400},
        {"battery_low_last_time": int((NOW + timedelta(days=30)).timestamp())},
        {"battery_low_last_time": float("nan")},
        {"battery_low_last_time": 1e300},
        {"battery_low_last_time": [WARNED_S]},
    ],
)
def test_what_a_glitching_device_claims_about_its_battery_is_not_taken(
    claim: dict[str, Any],
) -> None:
    """A flag that is no yes or no, a reading no battery gives, a time from
    before any device clock was set or far ahead: what is held stays."""
    held = updated_sleep(
        DeviceSleep(),
        _whole(battery_low=True, battery_protect=True, **RECORD, **WARNING),
        NOW,
    )
    assert updated_sleep(held, _changed(**claim), NOW) == held

    # and where nothing is held, nothing is made of it
    assert updated_sleep(DeviceSleep(), _changed(**claim), NOW) == updated_sleep(
        DeviceSleep(), _changed(), NOW,
    )


def test_a_device_clock_a_little_ahead_is_taken() -> None:
    """An hour ahead of Home Assistant's clock is a clock, not a glitch."""
    ahead = int((NOW + timedelta(hours=1)).timestamp())
    sleep = updated_sleep(
        DeviceSleep(), _whole(battery_protect_v=11.5, battery_protect_time=ahead), NOW,
    )
    assert sleep.protect_time == NOW + timedelta(hours=1)


def test_a_time_of_zero_is_the_devices_word_too() -> None:
    """0 replaces a time that was held: the protection acted again while the
    device's clock was not set. And 0 volts: there is no record (any more)."""
    held = updated_sleep(DeviceSleep(), _whole(battery_protect=True, **RECORD), NOW)

    again = updated_sleep(
        held,
        _changed(battery_protect_v=11.4, battery_protect_time=0),
        NOW + timedelta(days=2),
    )
    assert again.protect_volts == pytest.approx(11.4)
    assert again.protect_epoch == 0
    assert again.protect_time is None

    cleared = updated_sleep(
        again,
        _changed(battery_protect=False, battery_protect_v=0),
        NOW + timedelta(days=3),
    )
    assert cleared.battery_protect is False
    assert cleared.protect_volts == 0


def test_the_battery_values_stay_when_the_device_says_it_sleeps() -> None:
    """The last push before the sleep carries what changed: the alerts stand."""
    held = updated_sleep(
        DeviceSleep(),
        _whole(sleep_cause="critical", sleep_in_s=2, battery_low=True,
               battery_protect=True, **RECORD),
        NOW,
    )
    asleep = updated_sleep(
        held, _changed(sleep_state="sleeping", sleep_in_s=0), NOW + timedelta(seconds=3),
    )
    assert asleep.asleep
    assert asleep.battery_low is True
    assert asleep.battery_protect is True
    assert asleep.protect_volts == pytest.approx(11.62)
    assert asleep.protect_time == ACTED


# ---- the last low-battery warning ----------------------------------------------


def test_a_warning_that_was_over_before_a_push_got_through() -> None:
    """Under the level in the night, out of reach of the WiFi, and back when
    the car is started: the first push says battery_low false, and a time
    of the last warning that is new."""
    evening = updated_sleep(DeviceSleep(), _whole(), NOW - timedelta(hours=14))
    assert evening.low_time is None

    morning = updated_sleep(evening, _whole(**WARNING), NOW)
    assert morning.battery_low is False
    assert morning.low_time == WARNED
    assert morning.low_volts == pytest.approx(11.74)

    # the next one, days later, comes as a change
    later = NOW + timedelta(days=3)
    again = updated_sleep(
        morning,
        _changed(
            battery_low_last_v=11.69,
            battery_low_last_time=int(later.timestamp()) - 600,
        ),
        later,
    )
    assert again.battery_low is False
    assert again.low_time == later - timedelta(seconds=600)
    assert again.low_volts == pytest.approx(11.69)


def test_a_zero_does_not_take_the_last_warning_away() -> None:
    """The device keeps the record while it has power. After a power cut it
    sends 0 for both, in a whole push or as a change: what is known stays,
    until the next warning. A device that never said more than 0 has no
    record."""
    known = updated_sleep(DeviceSleep(), _whole(**WARNING), NOW)

    for status in (
        _whole(),
        _changed(battery_low_last_v=0, battery_low_last_time=0),
        _changed(battery_low_last_time=0),
        _changed(battery_low_last_v=0.0),
    ):
        cut = updated_sleep(known, status, NOW + timedelta(hours=2))
        assert cut.low_epoch == WARNED_S
        assert cut.low_time == WARNED
        assert cut.low_volts == pytest.approx(11.74)

    later = NOW + timedelta(days=1)
    again = updated_sleep(
        known,
        _changed(
            battery_low=True,
            battery_low_last_v=11.8,
            battery_low_last_time=int(later.timestamp()),
        ),
        later,
    )
    assert again.low_time == later
    assert again.low_volts == pytest.approx(11.8)

    none = updated_sleep(DeviceSleep(), _whole(), NOW)
    assert none.low_epoch == 0
    assert none.low_volts == 0
    assert none.low_time is None
    still_none = updated_sleep(none, _whole(), NOW + timedelta(hours=1))
    assert still_none.low_epoch == 0
    assert still_none.low_time is None


def test_the_last_warning_stays_when_the_device_says_it_sleeps() -> None:
    """Like the alerts themselves: the record is the device's last word."""
    held = updated_sleep(DeviceSleep(), _whole(**WARNING), NOW)
    asleep = updated_sleep(
        held, _changed(sleep_state="sleeping"), NOW + timedelta(minutes=5),
    )
    assert asleep.asleep
    assert asleep.low_time == WARNED
    assert asleep.low_volts == pytest.approx(11.74)


# ---- the short wake ------------------------------------------------------------


def test_a_short_wake_is_not_a_wake() -> None:
    """Asleep, up for seconds to say that the battery is low, asleep again:
    the Sleep state says asleep all along. The next start, a normal one, is
    a wake."""
    asleep = updated_sleep(
        DeviceSleep(), _whole(sleep_state="sleeping", sleep_cause="delay"), NOW,
    )
    assert sleep_state(asleep, online=False) == "asleep"

    # the first push of the short wake is a whole one
    up = updated_sleep(
        asleep, _whole(short_wake=True, battery_low=True), NOW + timedelta(hours=1),
    )
    assert up.short_wake
    # the device is up: a keep-awake that is wanted is asked for
    assert not up.asleep
    assert up.battery_low is True
    assert sleep_state(up, online=True) == "asleep"
    assert sleep_state(up, online=None) == "asleep"
    # its last push lost: it went back to sleep all the same
    assert sleep_state(up, online=False) == "asleep"

    # a push in `changed` mode within the short wake says so again
    still = updated_sleep(
        up,
        _changed(short_wake=True, batt_voltage="11.8V"),
        NOW + timedelta(hours=1, seconds=5),
    )
    assert still.short_wake
    assert sleep_state(still, online=True) == "asleep"

    down = updated_sleep(
        still,
        {"sleep_state": "sleeping", "short_wake": True, "sleep_cause": "delay"},
        NOW + timedelta(hours=1, seconds=12),
    )
    assert down.asleep
    assert not down.short_wake
    assert down.battery_low is True
    assert sleep_state(down, online=False) == "asleep"

    back = updated_sleep(down, _whole(battery_low=True), NOW + timedelta(hours=3))
    assert not back.asleep
    assert sleep_state(back, online=True) == "awake"


def test_the_last_push_of_a_short_wake_says_sleeping_and_short_wake() -> None:
    """Both in one status: the device is asleep after it, and the short wake
    is over with it. The next start says itself what it is."""
    up = updated_sleep(DeviceSleep(), _whole(short_wake=True, battery_low=True), NOW)
    assert up.short_wake
    assert not up.asleep

    down = updated_sleep(
        up, {"sleep_state": "sleeping", "short_wake": True}, NOW + timedelta(seconds=12),
    )
    assert down.asleep
    assert down.short_wake is False
    # (the Connected sensor still says on for a moment after that push)
    assert sleep_state(down, online=True) == "asleep"
    assert sleep_state(down, online=False) == "asleep"

    # the next start is one more short wake, or a normal wake
    again = updated_sleep(
        down, _whole(short_wake=True, battery_low=True), NOW + timedelta(hours=2),
    )
    assert again.short_wake
    assert sleep_state(again, online=True) == "asleep"
    normal = updated_sleep(down, _whole(battery_low=True), NOW + timedelta(hours=2))
    assert not normal.short_wake
    assert sleep_state(normal, online=True) == "awake"


def test_a_short_wake_that_becomes_a_normal_wake() -> None:
    """The battery is back, or somebody asked the device to stay: it says
    short_wake false, and from that push on it is awake."""
    up = updated_sleep(DeviceSleep(), _whole(short_wake=True), NOW)
    assert sleep_state(up, online=True) == "asleep"

    stays = updated_sleep(
        up, _changed(keep_awake_s=900), NOW + timedelta(seconds=10),
    )
    assert not stays.short_wake
    assert sleep_state(stays, online=True) == "awake"


@pytest.mark.parametrize(
    "status",
    [
        {"sleep_state": "awake", "batt_voltage": "13.9V"},
        {"sleep_state": "awake", "short_wake": "true"},
        {"sleep_state": "awake", "short_wake": 1},
        {"sleep_state": "awake", "short_wake": None},
        {"batt_voltage": "13.9V"},
    ],
)
def test_a_push_without_short_wake_is_no_short_wake(status: dict[str, Any]) -> None:
    """The firmware puts the key into every push. A device that said
    short_wake and now pushes without it (an older firmware was put on it,
    which may send no sleep key at all), or with something that is no plain
    yes, is awake: the Sleep state does not stick on asleep."""
    up = updated_sleep(DeviceSleep(), _whole(short_wake=True, battery_low=True), NOW)
    assert sleep_state(up, online=True) == "asleep"

    later = updated_sleep(up, status, NOW + timedelta(seconds=30))
    assert later.short_wake is False
    assert sleep_state(later, online=True) == "awake"
    # what the device said about its battery stands until it says otherwise
    assert later.battery_low is True


def test_what_counts_as_a_push_of_a_short_wake() -> None:
    """A status that says short_wake true, the last push of the wake
    included. Nothing else."""
    assert says_short_wake({"sleep_state": "awake", "short_wake": True})
    assert says_short_wake({"sleep_state": "sleeping", "short_wake": True})
    assert not says_short_wake({"sleep_state": "awake", "short_wake": False})
    assert not says_short_wake({"sleep_state": "awake"})
    assert not says_short_wake({"short_wake": 1})
    assert not says_short_wake({"short_wake": "true"})
    assert not says_short_wake(None)
    assert not says_short_wake([True])


def test_a_short_wake_goes_back_into_the_sleep_it_left() -> None:
    """A sleep with a wake time: a short wake does not start that time again.
    A wake that became a normal one ended the sleep: the next one counts anew."""
    awake = updated_sleep(
        DeviceSleep(),
        _whole(sleep_cause="request", sleep_in_s=3, wake_after_s=1800),
        NOW,
    )
    asleep = updated_sleep(
        awake, _changed(sleep_state="sleeping", sleep_in_s=0), NOW,
    )
    assert asleep.wakes_at == NOW + timedelta(seconds=1800)

    up = updated_sleep(
        asleep,
        _whole(short_wake=True, battery_low=True, wake_after_s=1800),
        NOW + timedelta(seconds=600),
    )
    assert up.wakes_at == asleep.wakes_at
    assert up.sleeps_at is None
    down = updated_sleep(
        up,
        {"sleep_state": "sleeping", "short_wake": True, "sleep_cause": "request"},
        NOW + timedelta(seconds=620),
    )
    assert down.wakes_at == asleep.wakes_at

    up = updated_sleep(
        down, _whole(short_wake=True, wake_after_s=1800), NOW + timedelta(seconds=1200),
    )
    stays = updated_sleep(up, _changed(), NOW + timedelta(seconds=1210))
    assert stays.wakes_at is None
    again = updated_sleep(
        stays,
        _changed(sleep_state="sleeping", sleep_cause="request"),
        NOW + timedelta(seconds=1300),
    )
    assert again.wakes_at == NOW + timedelta(seconds=1300 + 1800)


def test_a_short_wake_heard_only_by_its_last_push() -> None:
    """The one push that got through says sleeping and short_wake: asleep,
    in the sleep it left, and the short wake is over with it."""
    late = updated_sleep(
        DeviceSleep(),
        _whole(sleep_state="sleeping", short_wake=True, wake_after_s=1800),
        NOW,
    )
    assert late.asleep
    assert not late.short_wake
    assert late.wakes_at is None
    assert sleep_state(late, online=False) == "asleep"

    # the same in `changed` mode, on a device that was last heard awake
    # with a wake time asked for: that time does not start to count here
    awake = updated_sleep(DeviceSleep(), _whole(wake_after_s=1800), NOW)
    late = updated_sleep(
        awake, {"sleep_state": "sleeping", "short_wake": True}, NOW + timedelta(hours=5),
    )
    assert late.asleep
    assert not late.short_wake
    assert late.wakes_at is None


# ---- the entities ---------------------------------------------------------------


async def test_no_battery_entities_on_a_firmware_without_the_keys(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Firmware 6.0.0-beta.17: the Sleep state sensor, and no sensor without a value."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.sleep_status())

    assert hass.states.get(SLEEP_STATE).state == "awake"
    assert hass.states.get(BATTERY_LOW) is None
    assert hass.states.get(LAST_WARNED) is None
    assert hass.states.get(PROTECTION) is None
    assert hass.states.get(LAST_ACTED) is None


async def test_battery_low_last_warned_comes_with_its_own_key(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A build that sends the alerts without the record of the last warning:
    the other three entities, and no sensor without a value. Neither does a
    time that is none bring it. The first push with a time does, a 0 too."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    early = sim.alert_status(battery_low=True)
    early["status"] = _without_last_warning(early["status"])
    await sim.push_and_settle(early)
    assert hass.states.get(BATTERY_LOW).state == "on"
    assert hass.states.get(PROTECTION).state == "off"
    assert hass.states.get(LAST_ACTED).state == "unknown"
    assert hass.states.get(LAST_WARNED) is None

    await sim.push_and_settle(
        sim.alert_change(battery_low_last_time="last night", battery_low_last_v=1000),
    )
    assert hass.states.get(LAST_WARNED) is None

    await sim.push_and_settle(sim.alert_status(battery_low=True))
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == "unknown"
    assert warned.attributes["voltage"] is None


async def test_the_entities_come_with_the_keys_and_follow_the_pushes(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first push that carries the keys brings the four entities, once.
    Then they follow the pushes, and a push that leaves a key out leaves its
    entity as it is."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    assert hass.states.get(BATTERY_LOW) is None

    await sim.push_and_settle(sim.alert_status())
    low = hass.states.get(BATTERY_LOW)
    assert low.state == "off"
    assert low.attributes["device_class"] == "battery"
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == "unknown"
    assert warned.attributes["device_class"] == "timestamp"
    assert warned.attributes["voltage"] is None
    protection = hass.states.get(PROTECTION)
    assert protection.state == "off"
    assert protection.attributes["device_class"] == "problem"
    assert protection.attributes["voltage"] is None
    acted = hass.states.get(LAST_ACTED)
    assert acted.state == "unknown"
    assert acted.attributes["device_class"] == "timestamp"
    registry = er.async_get(hass)
    assert registry.async_get(LAST_ACTED).entity_category is EntityCategory.DIAGNOSTIC
    assert registry.async_get(LAST_WARNED).entity_category is EntityCategory.DIAGNOSTIC
    assert (
        registry.async_get(LAST_WARNED).unique_id
        == f"{sim.entry.entry_id}_battery_low_time"
    )
    assert registry.async_get(BATTERY_LOW).entity_category is None
    assert registry.async_get(PROTECTION).entity_category is None

    # pushes in `changed` mode: the two keys of every push, and what changed.
    # A warning that is given now: the alert, and the record of it
    await sim.push_and_settle(
        sim.alert_change(
            battery_low=True,
            battery_low_last_v=11.74,
            battery_low_last_time=int(NOW.timestamp()),
        ),
    )
    assert hass.states.get(BATTERY_LOW).state == "on"
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == NOW.isoformat()
    assert warned.attributes["voltage"] == pytest.approx(11.74)
    assert hass.states.get(PROTECTION).state == "off"

    await sim.push_and_settle(sim.alert_change(battery_protect=True, **RECORD))
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == ACTED.isoformat()
    assert hass.states.get(BATTERY_LOW).state == "on"

    # the battery is back: the alerts end, the record of the last time stays
    await sim.push_and_settle(
        sim.alert_change(battery_low=False, battery_protect=False),
    )
    assert hass.states.get(BATTERY_LOW).state == "off"
    protection = hass.states.get(PROTECTION)
    assert protection.state == "off"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == ACTED.isoformat()
    # (the warning is over, the record of it stays as well)
    assert hass.states.get(LAST_WARNED).state == NOW.isoformat()

    # once each, however many pushes follow: nothing was added a second time
    ids = [
        entry.unique_id
        for entry in er.async_entries_for_config_entry(registry, sim.entry.entry_id)
    ]
    assert sum(1 for unique_id in ids if "battery_" in unique_id) == 4
    assert "does not generate unique IDs" not in caplog.text


async def test_a_warning_of_the_night_is_heard_of_in_the_morning(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The battery falls under the level at night with no WiFi in reach, the
    device's short wakes deliver nothing, and the battery is back when the
    car is started: Battery low never turns on, and Battery low last warned
    changes to the time of the night, with the reading. That change is
    what an automation can wait for."""
    freezer.move_to(NOW - timedelta(hours=14))
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status(cause="delay", sleep_in_s=5))
    await sim.push(sim.alert_change("sleeping", sleep_in_s=0))
    await hass.async_block_till_done()
    assert hass.states.get(BATTERY_LOW).state == "off"
    assert hass.states.get(LAST_WARNED).state == "unknown"

    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    freezer.move_to(NOW)
    # (the history catch-up that a return after hours starts has its own tests)
    with patch("custom_components.wican._schedule_history_sync"):
        await sim.push_and_settle(sim.alert_status(**WARNING))

    assert hass.states.get(BATTERY_LOW).state == "off"
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == WARNED.isoformat()
    assert warned.attributes["voltage"] == pytest.approx(11.74)
    said = {
        entity_id: [
            event.data["new_state"].state
            for event in changes
            if event.data["entity_id"] == entity_id
        ]
        for entity_id in (BATTERY_LOW, LAST_WARNED)
    }
    assert "on" not in said[BATTERY_LOW]
    assert said[LAST_WARNED] == [WARNED.isoformat()]


async def test_a_power_cut_does_not_wipe_the_last_warning(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The device loses its record with its power and sends 0 from then on:
    the sensor keeps the time and the reading it has. The same after a
    restart of Home Assistant, where the sensor has them from before the
    restart. Something that is no time changes nothing either. The next
    warning replaces them."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status(**WARNING))
    assert hass.states.get(LAST_WARNED).state == WARNED.isoformat()

    def _stands() -> None:
        warned = hass.states.get(LAST_WARNED)
        assert warned.state == WARNED.isoformat()
        assert warned.attributes["voltage"] == pytest.approx(11.74)

    # power was cut: a whole push, and nothing on record
    await sim.push_and_settle(sim.alert_status())
    _stands()
    assert sim.coordinator.sleep.low_epoch == WARNED_S

    await sim.async_reload()
    assert sim.coordinator.sleep.low_epoch is None
    _stands()

    await sim.push_and_settle(sim.alert_status())
    assert sim.coordinator.sleep.low_epoch == 0
    _stands()

    await sim.push_and_settle(
        sim.alert_change(battery_low_last_time=86400, battery_low_last_v="low"),
    )
    _stands()

    freezer.tick(timedelta(seconds=60))
    again = NOW + timedelta(seconds=60)
    await sim.push_and_settle(
        sim.alert_change(
            battery_low=True,
            battery_low_last_v=11.8,
            battery_low_last_time=int(again.timestamp()),
        ),
    )
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == again.isoformat()
    assert warned.attributes["voltage"] == pytest.approx(11.8)


async def test_a_battery_alert_from_a_sleeping_device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The device sleeps, wakes for seconds to say that its battery is low,
    and sleeps again: Battery low turns on and stays on, and the Sleep state
    sensor says asleep all along. The same when the protection acts. The
    next start, a normal one, is a wake."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status(cause="delay", sleep_in_s=5))
    await sim.push(sim.alert_change("sleeping", sleep_in_s=0))
    await hass.async_block_till_done()
    assert hass.states.get(SLEEP_STATE).state == "asleep"
    assert hass.states.get(CONNECTED).state == "off"
    # asleep: the entities are there, with what the device last reported
    assert hass.states.get(BATTERY_LOW).state == "off"
    assert hass.states.get(PROTECTION).state == "off"
    assert hass.states.get(LAST_ACTED).state == "unknown"

    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    # (a minute: under the time that counts as a gap in the readings; what
    # becomes of a gap's catch-up in a short wake has its own tests below)
    freezer.tick(timedelta(seconds=60))
    await sim.push_and_settle(sim.alert_status(short_wake=True, battery_low=True))
    assert hass.states.get(BATTERY_LOW).state == "on"
    assert hass.states.get(SLEEP_STATE).state == "asleep"
    # the device is sending data for these seconds, and Connected says so
    assert hass.states.get(CONNECTED).state == "on"
    freezer.tick(timedelta(seconds=12))
    # the last push of a short wake: sleeping and short_wake in one status
    await sim.push(sim.alert_change("sleeping", short_wake=True, sleep_cause="delay"))
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == "off"
    assert hass.states.get(SLEEP_STATE).state == "asleep"
    assert sim.coordinator.sleep.asleep
    assert not sim.coordinator.sleep.short_wake
    assert hass.states.get(BATTERY_LOW).state == "on"

    # the battery protection acts on the sleeping device: one more short wake
    freezer.tick(timedelta(seconds=60))
    acted = NOW + timedelta(seconds=132)
    await sim.push_and_settle(
        sim.alert_status(
            short_wake=True,
            battery_low=True,
            battery_protect=True,
            battery_protect_v=11.62,
            battery_protect_time=int(acted.timestamp()),
        ),
    )
    freezer.tick(timedelta(seconds=12))
    await sim.push(
        sim.alert_change("sleeping", short_wake=True, sleep_cause="critical"),
    )
    await hass.async_block_till_done()

    said = [
        event.data["new_state"].state
        for event in changes
        if event.data["entity_id"] == SLEEP_STATE
    ]
    assert said
    assert set(said) == {"asleep"}
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == acted.isoformat()

    # the engine starts: a whole push that says nothing of a short wake
    freezer.tick(timedelta(seconds=60))
    await sim.push_and_settle(
        sim.alert_status(
            battery_low=True,
            battery_protect=True,
            battery_protect_v=11.62,
            battery_protect_time=int(acted.timestamp()),
        ),
    )
    assert hass.states.get(SLEEP_STATE).state == "awake"
    assert hass.states.get(BATTERY_LOW).state == "on"


@pytest.mark.parametrize(
    ("said_sleeping", "sleep_sensor"),
    [(True, "asleep"), (False, "unknown")],
)
async def test_the_battery_entities_keep_the_last_word_while_the_device_is_away(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
    said_sleeping: bool,
    sleep_sensor: str,
) -> None:
    """Asleep by its own word, or gone quiet without one (out of range), for
    hours: not connected, and the battery entities as the device last
    reported them, neither unavailable nor unknown."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(
        sim.alert_status(battery_low=True, battery_protect=True, **RECORD, **WARNING),
    )
    if said_sleeping:
        await sim.push(sim.alert_change("sleeping", sleep_cause="critical"))
        await hass.async_block_till_done()

    sim.go_stale()
    await sim.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(CONNECTED).state == "off"
    assert hass.states.get(SLEEP_STATE).state == sleep_sensor
    assert hass.states.get(BATTERY_LOW).state == "on"
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == WARNED.isoformat()
    assert warned.attributes["voltage"] == pytest.approx(11.74)
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == ACTED.isoformat()


async def test_the_battery_entities_across_a_restart_of_home_assistant(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """What the device last reported stands after the restart, until it says
    it again: a push in `changed` mode moves only the entity whose key it
    carries, a whole one is the device's word for all of them."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(
        sim.alert_status(battery_low=True, battery_protect=True, **RECORD),
    )
    await sim.push(sim.alert_change("sleeping", sleep_cause="critical"))
    await hass.async_block_till_done()

    await sim.async_reload()
    assert sim.coordinator.sleep.battery_low is None
    assert hass.states.get(BATTERY_LOW).state == "on"
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == ACTED.isoformat()

    # the battery is back at the wake voltage, and the push says only that
    await sim.push_and_settle(sim.alert_change(battery_protect=False))
    assert hass.states.get(BATTERY_LOW).state == "on"
    protection = hass.states.get(PROTECTION)
    assert protection.state == "off"
    assert protection.attributes["voltage"] == pytest.approx(11.62)
    assert hass.states.get(LAST_ACTED).state == ACTED.isoformat()

    # a whole push: the warning is over, and the protection acted once more
    # while the device's clock was not set
    await sim.push_and_settle(
        sim.alert_status(battery_protect=True, battery_protect_v=11.4),
    )
    assert hass.states.get(BATTERY_LOW).state == "off"
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] == pytest.approx(11.4)
    assert hass.states.get(LAST_ACTED).state == "unknown"


async def test_a_stored_state_that_says_nothing(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """Unknown before the restart: unknown after it, not a made-up off. A
    stored reading that is no number is no reading. An entry that had the
    entities has them at once, before the device says a word."""
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status())
    await hass.config_entries.async_unload(sim.entry.entry_id)
    await hass.async_block_till_done()

    mock_restore_cache(
        hass,
        [
            State(BATTERY_LOW, "unknown"),
            State(LAST_WARNED, "unknown", {"voltage": "low"}),
            State(PROTECTION, "on", {"voltage": "low"}),
        ],
    )
    await hass.config_entries.async_setup(sim.entry.entry_id)
    await hass.async_block_till_done()

    assert not sim.coordinator.sleep.reported
    assert hass.states.get(BATTERY_LOW).state == "unknown"
    warned = hass.states.get(LAST_WARNED)
    assert warned.state == "unknown"
    assert warned.attributes["voltage"] is None
    protection = hass.states.get(PROTECTION)
    assert protection.state == "on"
    assert protection.attributes["voltage"] is None
    assert hass.states.get(LAST_ACTED).state == "unknown"


# ---- no catch-up and no probe retry in a short wake -----------------------------


async def _asleep_device(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> MeatPiDeviceSimulator:
    """A device of firmware 6.0.0-beta.18 that has said that it sleeps."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status(cause="delay", sleep_in_s=5))
    await sim.push(sim.alert_change("sleeping", sleep_in_s=0))
    await hass.async_block_till_done()
    return sim


async def test_the_catch_up_of_a_silence_waits_through_a_short_wake(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """What the coordinator tells the webhook handler ("this push starts a
    catch-up"): not at a push of a short wake, the last one included, but
    at the first push that is none, however soon it comes. Once, and the
    silences themselves stay for the reader of the log."""
    sim = await _asleep_device(hass, hass_client, aioclient_mock, freezer)
    coordinator = sim.coordinator

    # two short wakes, each after hours of silence
    for _ in range(2):
        sim.go_stale()
        assert coordinator.handle_webhook_data(
            sim.alert_status(short_wake=True, battery_low=True),
        ) is False
        freezer.tick(timedelta(seconds=12))
        assert coordinator.handle_webhook_data(
            sim.alert_change("sleeping", short_wake=True),
        ) is False

    # the engine starts a minute later: no silence ended at this push, and
    # it is the one that starts the catch-up
    freezer.tick(timedelta(seconds=60))
    assert coordinator.handle_webhook_data(sim.alert_status(battery_low=True)) is True
    assert coordinator.handle_webhook_data(sim.alert_change()) is False
    assert len(coordinator.take_data_gaps()) == 2

    # a silence that a normal push ends is caught up at that push, as before
    sim.go_stale()
    assert coordinator.handle_webhook_data(sim.alert_status()) is True


async def test_a_short_wake_that_becomes_a_normal_wake_is_caught_up_then(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The device stays after all (somebody asked it to, the battery is
    back): the push that says short_wake false starts the catch-up."""
    sim = await _asleep_device(hass, hass_client, aioclient_mock, freezer)
    coordinator = sim.coordinator

    sim.go_stale()
    assert coordinator.handle_webhook_data(sim.alert_status(short_wake=True)) is False
    freezer.tick(timedelta(seconds=5))
    assert coordinator.handle_webhook_data(
        sim.alert_change(short_wake=True, batt_voltage="11.9V"),
    ) is False
    freezer.tick(timedelta(seconds=5))
    assert coordinator.handle_webhook_data(sim.alert_change(keep_awake_s=900)) is True
    assert coordinator.handle_webhook_data(sim.alert_change()) is False


async def test_no_catch_up_and_no_probe_retry_at_a_push_of_a_short_wake(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A sleeping device that the capability probe has not reached wakes for
    seconds after a long silence: neither the catch-up of that silence nor
    the retry of the probe is started, at the first push or at the last.
    Both are at the first push of the next normal wake."""
    sim = await _asleep_device(hass, hass_client, aioclient_mock, freezer)
    runtime = sim.entry.runtime_data
    runtime.probe_successful = False
    runtime.last_probe_retry = 0.0

    with (
        patch("custom_components.wican._schedule_history_sync") as catch_up,
        patch(
            "custom_components.wican._async_request_capability_probe", AsyncMock(),
        ) as probe,
    ):
        sim.go_stale()
        await sim.push_and_settle(sim.alert_status(short_wake=True, battery_low=True))
        freezer.tick(timedelta(seconds=12))
        await sim.push(sim.alert_change("sleeping", short_wake=True))
        await hass.async_block_till_done()
        catch_up.assert_not_called()
        probe.assert_not_called()
        # the retry was not spent either: the next normal push is not held back
        assert runtime.last_probe_retry == 0.0

        # the engine starts a minute later
        freezer.tick(timedelta(seconds=60))
        await sim.push_and_settle(sim.alert_status(battery_low=True))
        catch_up.assert_called_once()
        probe.assert_called_once()

        await sim.push_and_settle(sim.alert_change(battery_low=False))
        catch_up.assert_called_once()
        probe.assert_called_once()


async def test_a_probe_in_a_short_wake_starts_no_catch_up(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A push that reports a new address or a new firmware version asks for
    a probe, in a short wake as well, and a probe that reaches a device
    with a data logger asks for a catch-up. In a short wake that one is
    held, until the first push of a normal wake."""
    sim = await _asleep_device(hass, hass_client, aioclient_mock, freezer)
    runtime = sim.entry.runtime_data
    probes = sim.api.probe_calls

    with patch(
        "custom_components.wican._async_request_history_sync", AsyncMock(),
    ) as run:
        # no run lately: nothing but the short wake holds one back
        runtime.last_history_sync = 0.0
        sim.reboot(fw_version="6.0.2")
        freezer.tick(timedelta(seconds=60))
        await sim.push_and_settle(sim.alert_status(short_wake=True, battery_low=True))
        assert sim.api.probe_calls > probes
        assert runtime.probe_successful
        run.assert_not_called()
        freezer.tick(timedelta(seconds=12))
        await sim.push(sim.alert_change("sleeping", short_wake=True))
        await hass.async_block_till_done()
        run.assert_not_called()

        freezer.tick(timedelta(seconds=60))
        await sim.push_and_settle(sim.alert_status(battery_low=True))
        run.assert_called_once()


# ---- keep awake -----------------------------------------------------------------


async def test_a_keep_awake_is_asked_for_at_a_short_wakes_push(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Wanted while the device sleeps: the lease is asked for when the device
    pushes, in a short wake as in any other wake. The device then stays, and
    says so: awake from that push on."""
    freezer.move_to(NOW)
    sim = await _device(hass, hass_client, aioclient_mock)
    await sim.push_and_settle(sim.alert_status(cause="delay", sleep_in_s=5))
    await sim.push(sim.alert_change("sleeping", sleep_in_s=0))
    await hass.async_block_till_done()
    sim.api.mode = "offline"
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert sim.api.keep_awake_calls == []

    sim.api.mode = "ok"
    freezer.tick(timedelta(seconds=40))
    await sim.push_and_settle(sim.alert_status(short_wake=True, battery_low=True))
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]
    assert hass.states.get(SLEEP_STATE).state == "asleep"

    await sim.push_and_settle(sim.alert_change(keep_awake_s=880))
    assert hass.states.get(SLEEP_STATE).state == "awake"
    assert sim.api.keep_awake_calls == [KEEP_AWAKE_LEASE_SECONDS]
