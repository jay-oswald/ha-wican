"""Test the WiCAN coordinator."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, call, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from custom_components.wican.coordinator import MeatPiDataUpdateCoordinator

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)


async def test_coordinator_initialization(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test coordinator initializes correctly."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    assert coordinator.config_entry == mock_config_entry
    # Coordinator name is the domain (lowercase)
    assert coordinator.name == "wican"
    assert coordinator.update_interval == timedelta(minutes=5)
    # Data is None until first update
    assert coordinator.data is None


async def test_coordinator_first_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test coordinator first refresh succeeds."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    await coordinator.async_config_entry_first_refresh()

    # Should succeed with empty data (push-based integration)
    assert coordinator.data == {}
    assert coordinator.last_update_success is True


async def test_coordinator_handle_webhook_data(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test coordinator handles webhook data."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    await coordinator.async_config_entry_first_refresh()

    # Simulate webhook data
    coordinator.handle_webhook_data(mock_webhook_data)

    assert coordinator.data == mock_webhook_data
    assert coordinator.last_update_success is True


async def test_coordinator_device_identity_validation_success(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test device identity validation passes for correct device."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    # Device ID matches config entry
    coordinator.handle_webhook_data(mock_webhook_data)

    assert coordinator.data == mock_webhook_data


async def test_coordinator_device_identity_validation_fails(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test device identity validation rejects wrong device."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    # Change device_id to simulate wrong device
    wrong_device_data = mock_webhook_data.copy()
    wrong_device_data["status"]["device_id"] = "different_device_456"

    with pytest.raises(ConfigEntryError):
        coordinator.handle_webhook_data(wrong_device_data)


async def test_coordinator_device_identity_validation_no_device_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test device identity validation skipped when no device_id."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    # Remove device_id from webhook data
    no_device_id_data = mock_webhook_data.copy()
    del no_device_id_data["status"]["device_id"]

    # Should not raise exception (backward compatibility)
    coordinator.handle_webhook_data(no_device_id_data)

    assert coordinator.data == no_device_id_data


async def test_coordinator_normalize_sensor_value_voltage(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test sensor value normalization for voltage."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    # Standard format (no space before unit)
    assert coordinator.normalize_sensor_value("batt_voltage", "12.5V") == 12.5
    assert coordinator.normalize_sensor_value("batt_voltage", "11.3V") == 11.3

    # Format with space before unit — reported firmware variant: "12 V"
    assert coordinator.normalize_sensor_value("batt_voltage", "12.5 V") == 12.5
    assert coordinator.normalize_sensor_value("batt_voltage", "12 V") == 12.0

    # Lowercase unit suffix
    assert coordinator.normalize_sensor_value("batt_voltage", "12.5v") == 12.5
    assert coordinator.normalize_sensor_value("batt_voltage", "12.5 v") == 12.5

    # Leading/trailing whitespace in the whole string
    assert coordinator.normalize_sensor_value("batt_voltage", " 12.5V ") == 12.5

    # Invalid voltage format — should return raw string
    assert coordinator.normalize_sensor_value("batt_voltage", "invalid") == "invalid"

    # Non-voltage key — should not strip "V"
    assert coordinator.normalize_sensor_value("other_key", "12.5V") == "12.5V"


async def test_coordinator_normalize_sensor_value_numeric_strings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test sensor value normalization for numeric strings."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    # Integer strings
    assert coordinator.normalize_sensor_value("some_key", "42") == 42
    assert coordinator.normalize_sensor_value("some_key", "1500") == 1500

    # Float strings
    assert coordinator.normalize_sensor_value("some_key", "3.14") == 3.14
    assert coordinator.normalize_sensor_value("some_key", "90.5") == 90.5

    # Negative numbers
    assert coordinator.normalize_sensor_value("some_key", "-10") == -10
    assert coordinator.normalize_sensor_value("some_key", "-3.5") == -3.5

    # Non-numeric strings
    assert coordinator.normalize_sensor_value("some_key", "text") == "text"
    assert coordinator.normalize_sensor_value("some_key", "Online") == "Online"


async def test_coordinator_normalize_sensor_value_none(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test sensor value normalization handles None."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    assert coordinator.normalize_sensor_value("any_key", None) is None


async def test_coordinator_update_listeners_called(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test coordinator notifies listeners on data update."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    listener_called = False

    def listener():
        nonlocal listener_called
        listener_called = True

    unsub = coordinator.async_add_listener(listener)

    # Update data should trigger listener
    coordinator.handle_webhook_data(mock_webhook_data)

    assert listener_called is True
    
    # Clean up to avoid lingering timer errors
    unsub()
    # Cancel the coordinator's refresh timer
    if hasattr(coordinator, "_unsub_refresh") and coordinator._unsub_refresh:
        coordinator._unsub_refresh()


async def test_coordinator_fallback_polling(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Test coordinator handles fallback polling (keeps last data)."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    # Set initial data via webhook
    coordinator.handle_webhook_data(mock_webhook_data)
    initial_data = coordinator.data

    # Simulate time passing (trigger polling update)
    future = dt_util.utcnow() + timedelta(minutes=6)
    async_fire_time_changed(hass, future)
    await hass.async_block_till_done()

    # Data should remain the same (push-based, no polling fetch)
    assert coordinator.data == initial_data


async def test_coordinator_becomes_unavailable_when_stale(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """Device goes unavailable when no push arrives within the staleness window."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    # A fresh push keeps the device available.
    coordinator.handle_webhook_data(mock_webhook_data)
    assert await coordinator._async_update_data() == coordinator.data

    # Simulate a long silence: move last push well past the staleness threshold.
    coordinator._last_push = dt_util.utcnow() - timedelta(hours=3)

    from homeassistant.helpers.update_coordinator import UpdateFailed

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_coordinator_recovers_after_new_push(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """A new push after staleness recovers availability."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()

    coordinator.handle_webhook_data(mock_webhook_data)
    coordinator._last_push = dt_util.utcnow() - timedelta(hours=3)

    from homeassistant.helpers.update_coordinator import UpdateFailed

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    # New push refreshes the timestamp and clears the stale state.
    coordinator.handle_webhook_data(mock_webhook_data)
    assert coordinator.last_update_success is True
    assert await coordinator._async_update_data() == coordinator.data


async def test_coordinator_first_device_id_acceptance(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test coordinator accepts device_id on first webhook (no stored device_id)."""
    # Create config entry without device_id
    config_entry = MockConfigEntry(
        domain="wican",
        data={
            "host": "wican_test.local",
            "webhook_id": "test_webhook_new",
            # No device_id in config
        },
        title="WiCAN Device",
        unique_id="test_unique_new",
    )
    config_entry.add_to_hass(hass)
    
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    
    # Allow webhook registration to complete
    import asyncio
    await asyncio.sleep(0.1)
    
    # Send webhook with device_id for the first time
    webhook_data = {
        "status": {"device_id": "new_device_abc123"},
        "bus": "0",
        "type": "rx",
        "ts": 12345,
        "frame": []
    }
    
    coordinator = config_entry.runtime_data.coordinator
    # This should not raise an error - first time device_id is accepted
    coordinator.handle_webhook_data(webhook_data)
    
    # Verify data was stored
    assert coordinator.data.get("status", {}).get("device_id") == "new_device_abc123"


async def test_coordinator_normalize_numeric_strings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test coordinator normalize_sensor_value with numeric strings."""
    mock_config_entry.add_to_hass(hass)
    
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    
    coordinator = mock_config_entry.runtime_data.coordinator
    
    # Test integer string
    assert coordinator.normalize_sensor_value("test", "123") == 123
    
    # Test float string  
    assert coordinator.normalize_sensor_value("test", "45.67") == 45.67
    
    # Test negative numbers
    assert coordinator.normalize_sensor_value("test", "-89") == -89
    assert coordinator.normalize_sensor_value("test", "-12.34") == -12.34
    
    # Test non-numeric string fallback
    assert coordinator.normalize_sensor_value("test", "not_a_number") == "not_a_number"
    assert coordinator.normalize_sensor_value("test", "12.34.56") == "12.34.56"


async def test_coordinator_get_sensor_value(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test coordinator get_sensor_value method."""
    mock_config_entry.add_to_hass(hass)
    
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    
    coordinator = mock_config_entry.runtime_data.coordinator
    
    # Add some data
    webhook_data = {
        "status": {"wifi_mode": "Station", "batt_voltage": "13.2V"},
        "bus": "0",
        "type": "rx",
        "ts": 12345,
        "frame": []
    }
    coordinator.handle_webhook_data(webhook_data)
    
    # Test get_sensor_value method
    assert coordinator.get_sensor_value("status") is not None
    assert coordinator.get_sensor_value("bus") == "0"
    assert coordinator.get_sensor_value("nonexistent") is None


async def test_coordinator_numeric_string_conversion_edge_cases(
    hass: HomeAssistant,
    hass_client,
) -> None:
    """Test coordinator handles numeric string edge cases."""
    from unittest.mock import patch
    from homeassistant.const import CONF_WEBHOOK_ID
    from custom_components.wican.const import DOMAIN
    from tests.conftest import MockConfigEntry
    
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "mdns": "http://wican_test.local",
            CONF_WEBHOOK_ID: "test_webhook",
        },
        title="WiCAN Test",
    )
    entry.add_to_hass(hass)
    
    with patch("custom_components.wican._async_register_webhook_on_device", return_value=True):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    
    client = await hass_client()
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    
    # Test invalid numeric string conversion
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={
            "status": {
                "wifi_mode": "123.456.789",  # Looks numeric but invalid float
                "batt_voltage": "12.5"  # Valid float
            }
        }
    )
    await hass.async_block_till_done()
    
    # Verify entities handled the data
    state = hass.states.get("sensor.wican_test_wifi_mode")
    assert state is not None





async def test_rotating_payload_keys_are_capped(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webhook_data: dict,
) -> None:
    """A firmware emitting ever-new top-level keys cannot grow memory.

    Regression (L2): coordinator._data merged every push key forever.
    Known keys keep refreshing; new ones stop at the cap.
    """
    from custom_components.wican.const import MAX_COORDINATOR_KEYS

    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    await coordinator.async_config_entry_first_refresh()
    coordinator.handle_webhook_data(mock_webhook_data)

    for i in range(MAX_COORDINATOR_KEYS * 2):
        coordinator.handle_webhook_data(
            {"status": {"device_id": "test_device_123"}, f"junk_{i}": i},
        )

    assert len(coordinator.data) <= MAX_COORDINATOR_KEYS
    # Known keys still refresh past the cap.
    coordinator.handle_webhook_data(
        {"status": {"device_id": "test_device_123", "uptime": "new"}},
    )
    assert coordinator.data["status"]["uptime"] == "new"


async def test_refresh_override_passes_on_what_it_is_given(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The quiet refresh replaces log_failures and nothing else.

    _async_refresh is private to Home Assistant's coordinator, which calls it
    with keywords. A parameter a later release adds must reach the base class
    as given, not fail the refresh of every device with a TypeError.
    """
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)

    with patch.object(
        DataUpdateCoordinator, "_async_refresh", new_callable=AsyncMock,
    ) as base:
        await coordinator._async_refresh(  # noqa: SLF001
            log_failures=True, scheduled=True, added_by_a_later_release=1,
        )
        await coordinator._async_refresh(True, True)  # noqa: SLF001

    assert base.await_args_list == [
        call(False, scheduled=True, added_by_a_later_release=1),
        call(False, True),
    ]


async def test_staleness_timer_marks_device_offline_at_threshold(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer,
) -> None:
    """Offline detection fires at staleness_threshold() rather than waiting 300s."""
    from datetime import timedelta
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.wican.const import CONF_POST_INTERVAL, DOMAIN

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=mock_config_entry.title,
        data=mock_config_entry.data,
        options={CONF_POST_INTERVAL: 15},
        unique_id="staleness_timer_test",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    coordinator.handle_webhook_data({"status": {"device_id": "test_device_123"}})
    await hass.async_block_till_done()
    assert coordinator.device_online is True

    # Still online just before the 120s threshold.
    freezer.tick(timedelta(seconds=110))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.device_online is True

    # Flips offline right past 120s (well before the 300s periodic poll).
    freezer.tick(timedelta(seconds=12))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.device_online is False

    # Unload cancels cleanly even when a new timer is armed.
    coordinator.handle_webhook_data({"status": {"device_id": "test_device_123"}})
    assert coordinator._staleness_unsub is not None  # noqa: SLF001
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert coordinator._staleness_unsub is None  # noqa: SLF001


async def test_staleness_timer_reschedules_on_post_interval_and_restore(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer,
) -> None:
    """Fresh restored last_seen arms a timer for remaining time; option updates reschedule it."""
    from datetime import timedelta
    from homeassistant.core import State
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import (
        async_fire_time_changed,
        mock_restore_cache,
    )

    from custom_components.wican.const import CONF_POST_INTERVAL, DOMAIN

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=mock_config_entry.title,
        data=mock_config_entry.data,
        options={CONF_POST_INTERVAL: 15},
        unique_id="staleness_reschedule_test",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Simulate restart 60s after last push (60s left before 120s threshold).
    seen = dt_util.utcnow() - timedelta(seconds=60)
    mock_restore_cache(hass, [State("sensor.wican_device_last_seen", seen.isoformat())])
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    assert coordinator.device_online is True

    # Raising post_interval to 40s pushes threshold out to 200s (140s left, still < 300s).
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_POST_INTERVAL: 40},
    )
    await hass.async_block_till_done()

    freezer.tick(timedelta(seconds=70))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.device_online is True

    freezer.tick(timedelta(seconds=75))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.device_online is False


@pytest.mark.parametrize(
    ("raw_uptime", "expected"),
    [
        ("00:00:00", 0),
        ("01:00:00", 3600),
        ("01:23:45", 5025),
        ("0d 01:02:03", 3723),
        ("2d 03:04:05", 183845),
        ("3600", 3600),
        (12345, 12345),
        ("N/A", None),
        ("garbage", None),
        ("-5", None),
        ("", None),
    ],
)
def test_normalize_uptime_seconds(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    raw_uptime: str | int,
    expected: int | None,
) -> None:
    """Firmware uptime strings and restored numeric values convert to seconds."""
    coordinator = MeatPiDataUpdateCoordinator(hass, mock_config_entry)
    assert coordinator.normalize_sensor_value("uptime", raw_uptime) == expected
