"""Test the WiCAN device_tracker platform."""

from __future__ import annotations

import pytest
from unittest.mock import patch

from homeassistant.components.device_tracker import SourceType
from homeassistant.const import STATE_HOME, STATE_NOT_HOME, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wican.const import (
    CONF_DEVICE_TYPE,
    CONF_HAS_REPORTED_GPS,
    DOMAIN,
)
from custom_components.wican.device_tracker import MeatPiDeviceTrackerEntity
from custom_components.wican.devices import (
    DEVICE_TYPE_ESPNETLINK,
    DEVICE_TYPE_GENERIC,
    DEVICE_TYPE_WICAN,
    DEVICE_TYPE_WICAN_PRO,
    DEVICE_TYPE_WICAN_USB,
)


@pytest.fixture
def gps_config_entry(mock_config_entry: MockConfigEntry) -> MockConfigEntry:
    """Return a config entry for a GPS-capable device (WiCAN Pro)."""
    return MockConfigEntry(
        domain=mock_config_entry.domain,
        title=mock_config_entry.title,
        data={**mock_config_entry.data, "hw_version": "WiCAN-Pro"},
        options=mock_config_entry.options,
        unique_id=mock_config_entry.unique_id,
    )


@pytest.fixture
def mock_gps_data():
    """Fixture for GPS webhook data."""
    return {
        "status": {
            "device_id": "test_device_123",  # Match conftest device_id format
            "fw_version": "2.00",
        },
        "gps": {
            "latitude": 37.7749,
            "longitude": -122.4194,
            "accuracy": 10,
            "altitude": 25.5,
            "speed": 15.3,
            "heading": 180,
        },
    }


async def test_device_tracker_setup(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker entity is created on setup for GPS-capable devices."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()

    # Verify device_tracker entity was created
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state is not None
    
    # Initially should be unavailable (no GPS data yet)
    assert state.state == STATE_UNAVAILABLE


async def test_device_tracker_gps_update(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
) -> None:
    """Test device tracker updates with GPS data from webhook."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Send GPS data via coordinator
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    # Verify GPS coordinates are set
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state is not None
    
    # State should be "not_home" (unless in a defined zone)
    assert state.state == STATE_NOT_HOME
    
    # Verify attributes
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194
    assert state.attributes["gps_accuracy"] == 10
    assert state.attributes["source_type"] == SourceType.GPS
    
    # Verify extra attributes
    assert state.attributes["altitude"] == 25.5
    assert state.attributes["speed"] == 15.3
    assert state.attributes["heading"] == 180


async def test_device_tracker_invalid_coordinates(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker handles invalid GPS coordinates."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()

    # Send invalid GPS data
    invalid_gps_data = {
        "status": {"device_id": "test_device_123"},
        "gps": {
            "latitude": 999.0,  # Invalid latitude
            "longitude": -122.4194,
        },
    }

    coordinator = gps_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(invalid_gps_data)
    await hass.async_block_till_done()

    # Entity should remain unavailable
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.state == STATE_UNAVAILABLE


async def test_device_tracker_missing_gps_data(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker when GPS data is missing from webhook."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()

    # Send webhook data without GPS
    no_gps_data = {
        "status": {
            "device_id": "test_device_123",
            "fw_version": "2.00",
        },
    }

    coordinator = gps_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(no_gps_data)
    await hass.async_block_till_done()

    # Entity should remain unavailable
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.state == STATE_UNAVAILABLE


async def test_device_tracker_partial_gps_data(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker with partial GPS data (missing optional fields)."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Send GPS data with only required fields
    partial_gps_data = {
        "status": {"device_id": "test_device_123"},
        "gps": {
            "latitude": 37.7749,
            "longitude": -122.4194,
            # No accuracy, altitude, speed, heading
        },
    }

    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(partial_gps_data)
    await hass.async_block_till_done()

    # Entity should be available with default accuracy
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.state == STATE_NOT_HOME
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194
    assert state.attributes["gps_accuracy"] == 0
    
    # Optional attributes should not be present
    assert "altitude" not in state.attributes
    assert "speed" not in state.attributes
    assert "heading" not in state.attributes


async def test_device_tracker_state_restoration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
) -> None:
    """Test device tracker restores last known location."""
    mock_config_entry.add_to_hass(hass)
    
    # Set up and send GPS data
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194

    # Unload and reload
    await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Verify location was restored
    state = hass.states.get(entity_id)
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194


async def test_device_tracker_zone_matching(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
) -> None:
    """Test device tracker provides GPS data for zone matching."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Send GPS data
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    # Verify GPS coordinates are available for zone matching
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    # Zone matching happens automatically via HA core
    # This test verifies the entity provides correct GPS data for zone matching
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194


async def test_device_tracker_unique_id(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker has correct unique ID."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entity_id = "device_tracker.wican_device_location"
    
    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    assert entry.unique_id == f"{gps_config_entry.entry_id}_device_tracker"


async def test_device_tracker_icon(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker has correct icon."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.attributes["icon"] == "mdi:map-marker"


async def test_device_tracker_source_type(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
) -> None:
    """Test device tracker reports GPS as source type."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.attributes["source_type"] == SourceType.GPS


async def test_device_tracker_gps_restoration_value_errors(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker GPS restoration handles ValueError/TypeError."""
    from unittest.mock import Mock
    from custom_components.wican.device_tracker import MeatPiDeviceTrackerEntity
    
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()
    
    entity_id = "device_tracker.wican_device_location"
    entity_registry = er.async_get(hass)
    entry = entity_registry.async_get(entity_id)
    
    # Get the entity
    entity = None
    for component in hass.data["entity_components"].values():
        for ent in component.entities:
            if ent.entity_id == entity_id:
                entity = ent
                break
    
    assert entity is not None
    
    # Mock get_last_state with invalid data types
    mock_state = Mock()
    mock_state.attributes = {
        "latitude": "invalid",  # String instead of float
        "longitude": None,  # None instead of float
        "gps_accuracy": "abc",  # Invalid int
        "altitude": {},  # Invalid type
        "speed": [],  # Invalid type
        "heading": "north",  # Invalid type
    }
    
    with patch.object(entity, "async_get_last_state", return_value=mock_state):
        await entity.async_added_to_hass()
        # Should handle all exceptions gracefully - no crash


async def test_device_tracker_gps_invalid_coordinate_logging(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker logs warning for invalid coordinates."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()
    
    # Update coordinator with invalid coordinates
    gps_config_entry.runtime_data.coordinator.data = {
        "status": {
            "device_id": "test_device_123",
        },
        "gps": {
            "latitude": 999.0,  # Invalid
            "longitude": 999.0,  # Invalid
        },
    }
    gps_config_entry.runtime_data.coordinator.async_set_updated_data(
        gps_config_entry.runtime_data.coordinator.data
    )
    await hass.async_block_till_done()
    
    # Verify entity didn't update with invalid data
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.state == STATE_UNAVAILABLE


async def test_device_tracker_gps_parse_error_logging(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
) -> None:
    """Test device tracker logs warning for GPS parse errors."""
    gps_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(gps_config_entry.entry_id)
    await hass.async_block_till_done()
    
    # Update coordinator with unparseable GPS data
    gps_config_entry.runtime_data.coordinator.data = {
        "status": {
            "device_id": "test_device_123",
        },
        "gps": {
            "latitude": "not_a_number",
            "longitude": {"invalid": "type"},
        },
    }
    gps_config_entry.runtime_data.coordinator.async_set_updated_data(
        gps_config_entry.runtime_data.coordinator.data
    )
    await hass.async_block_till_done()
    
    # Verify entity remains unavailable
    entity_id = "device_tracker.wican_device_location"
    state = hass.states.get(entity_id)
    assert state.state == STATE_UNAVAILABLE


async def test_tracker_device_info_matches_shared_entity_info(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
) -> None:
    """The tracker registers the same manufacturer/model as other entities.

    Regression (L6): the tracker hardcoded manufacturer="MeatPi" and
    model=hw_version-or-"Unknown" while every other entity derives both
    from the device profile — the registry entry flip-flopped depending
    on which entity registered last.
    """
    entry = init_integration
    profile = entry.runtime_data.device_profile

    from custom_components.wican.device_tracker import MeatPiDeviceTrackerEntity

    tracker_info = MeatPiDeviceTrackerEntity(entry).device_info

    assert tracker_info["manufacturer"] == profile.manufacturer
    assert tracker_info["model"] == (
        entry.data.get("hw_version") or profile.model
    )
    assert tracker_info["identifiers"] == {
        ("wican", entry.data.get("device_id") or entry.entry_id),
    }


@pytest.mark.parametrize(
    ("reported", "connections", "serial_number"),
    [
        (
            {"mac": "aa:bb:cc:dd:ee:ff", "device_id": "test_device_123"},
            {(dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")},
            "test_device_123",
        ),
        ({}, set(), None),
    ],
    ids=["known", "not known yet"],
)
async def test_device_has_its_mac_address_and_serial_number_once_known(
    hass: HomeAssistant,
    gps_config_entry: MockConfigEntry,
    reported: dict[str, str],
    connections: set[tuple[str, str]],
    serial_number: str | None,
) -> None:
    """The MAC address and the serial number reach the device registry.

    Both are given to the device info when it is made, and only once the
    device said them (pull request #125): setting them by key afterwards
    stops working in Home Assistant 2027.12. An entry that has not heard
    from its device has a device without them, not one with empty values.
    """
    data = {
        key: value
        for key, value in gps_config_entry.data.items()
        if key != "device_id"
    }
    entry = MockConfigEntry(
        domain=gps_config_entry.domain,
        title=gps_config_entry.title,
        data={**data, **reported},
        options=gps_config_entry.options,
        unique_id=gps_config_entry.unique_id,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.wican._async_register_webhook_on_device",
        return_value=True,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # The tracker (made at setup for a WiCAN PRO) and every other entity
    # register the one device.
    assert er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{entry.entry_id}_device_tracker",
    )
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].connections == connections
    assert devices[0].serial_number == serial_number

    tracker_info = MeatPiDeviceTrackerEntity(entry).device_info
    if reported:
        assert tracker_info["connections"] == connections
        assert tracker_info["serial_number"] == serial_number


async def test_device_tracker_restore_rejects_out_of_range_coordinates(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A corrupt restored location (lat=999) is not resurrected.

    Regression (L5): restore only suppressed parse errors; live fixes
    validate range but restored values skipped that gate.
    """
    from unittest.mock import Mock, patch

    from custom_components.wican.device_tracker import MeatPiDeviceTrackerEntity

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    entity = MeatPiDeviceTrackerEntity(mock_config_entry)
    entity.hass = hass
    mock_state = Mock()
    mock_state.attributes = {"latitude": 999.0, "longitude": 20.0}

    with patch.object(entity, "async_get_last_state", return_value=mock_state):
        await entity.async_added_to_hass()

    assert entity.latitude is None
    assert entity.longitude is None


async def test_device_tracker_restore_accepts_valid_coordinates(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A sane restored location comes back."""
    from unittest.mock import Mock, patch

    from custom_components.wican.device_tracker import MeatPiDeviceTrackerEntity

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    entity = MeatPiDeviceTrackerEntity(mock_config_entry)
    entity.hass = hass
    mock_state = Mock()
    mock_state.attributes = {"latitude": -37.81, "longitude": 144.96}

    with patch.object(entity, "async_get_last_state", return_value=mock_state):
        await entity.async_added_to_hass()

    assert entity.latitude == -37.81
    assert entity.longitude == 144.96


@pytest.mark.parametrize(
    "device_type",
    [DEVICE_TYPE_WICAN, DEVICE_TYPE_WICAN_USB],
)
async def test_device_tracker_skipped_for_non_gps_device(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_type: str,
) -> None:
    """Non-GPS devices do not create a permanently unavailable tracker entity."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WiCAN Device",
        data={**mock_config_entry.data, CONF_DEVICE_TYPE: device_type},
        options=mock_config_entry.options,
        unique_id=f"{mock_config_entry.unique_id}_{device_type}",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = "device_tracker.wican_device_location"
    assert hass.states.get(entity_id) is None

    coordinator = entry.runtime_data.coordinator
    # Status-only, non-dict GPS, and out-of-range GPS pushes must not create one.
    for payload in (
        {"status": {"device_id": "test_device_123", "batt_voltage": "12.5V"}},
        {"status": {"device_id": "test_device_123"}, "gps": "not-a-dict"},
        {
            "status": {"device_id": "test_device_123"},
            "gps": {"latitude": 999.0, "longitude": -122.4},
        },
    ):
        coordinator.handle_webhook_data(payload)
        await hass.async_block_till_done()
        assert hass.states.get(entity_id) is None

    # Unloading while still deferred cleans up the listener cleanly.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "device_type",
    [DEVICE_TYPE_WICAN_PRO, DEVICE_TYPE_ESPNETLINK, DEVICE_TYPE_GENERIC],
)
async def test_device_tracker_eager_for_gps_device_types(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_type: str,
) -> None:
    """GPS-capable device profiles create the tracker eagerly on setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="GPS Device",
        data={**mock_config_entry.data, CONF_DEVICE_TYPE: device_type},
        options=mock_config_entry.options,
        unique_id=f"{mock_config_entry.unique_id}_{device_type}",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("device_tracker.gps_device_location")
    assert state is not None
    assert state.state == STATE_UNAVAILABLE


async def test_device_tracker_lazy_creation_persists_across_unavailable_restart(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
) -> None:
    """A non-GPS profile that reports GPS creates the tracker and keeps it across restarts."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = "device_tracker.wican_device_location"
    assert hass.states.get(entity_id) is None

    # First valid GPS fix creates the tracker and seeds coordinates immediately.
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_NOT_HOME
    assert state.attributes["latitude"] == 37.7749
    assert state.attributes["longitude"] == -122.4194
    assert mock_config_entry.data.get(CONF_HAS_REPORTED_GPS) is True

    # Simulate going unavailable (HA strips lat/lon attributes from restore cache).
    coordinator.last_update_success = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE

    # Unload after lazy creation must not double-unsubscribe; setup recreates eagerly.
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None


async def test_device_tracker_created_when_profile_upgrades_to_gps_capable(
    hass: HomeAssistant,
    hass_client,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A manually added entry upgraded to WiCAN Pro gets its tracker without a fix."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Manual Pro",
        data={
            "host": "http://192.168.1.100",
            "webhook_id": "manual_pro_hook",
        },
        options=mock_config_entry.options,
        unique_id="manual_pro_unique",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = "device_tracker.manual_pro_location"
    assert hass.states.get(entity_id) is None

    client = await hass_client()
    # First push reports WiCAN-PRO hardware without GPS, upgrading device_profile.
    resp = await client.post(
        "/api/webhook/manual_pro_hook",
        json={"status": {"hw_version": "WiCAN-PRO", "batt_voltage": "12.5V"}},
    )
    assert resp.status in (200, 204)
    await hass.async_block_till_done()
    assert entry.runtime_data.device_profile.supports_gps is True

    # Next push notifies listeners with the upgraded GPS-capable profile.
    resp = await client.post(
        "/api/webhook/manual_pro_hook",
        json={"status": {"hw_version": "WiCAN-PRO", "batt_voltage": "12.6V"}},
    )
    assert resp.status in (200, 204)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE
    assert entry.data.get(CONF_HAS_REPORTED_GPS) is None


def _leftover_tracker(
    hass: HomeAssistant, entry: MockConfigEntry, object_id: str,
) -> str:
    """Register the tracker a release before this one made for every entry."""
    return er.async_get(hass).async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"{entry.entry_id}_device_tracker",
        config_entry=entry,
        suggested_object_id=object_id,
    ).entity_id


@pytest.mark.parametrize("hw_version", ["WiCAN-OBD", "WiCAN-USB"])
async def test_leftover_tracker_of_a_device_without_gps_is_removed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_gps_data: dict,
    hw_version: str,
) -> None:
    """An install from before: the tracker that never had a position goes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WiCAN Device",
        data={**mock_config_entry.data, "hw_version": hw_version},
        options=mock_config_entry.options,
        unique_id=mock_config_entry.unique_id,
    )
    entry.add_to_hass(hass)
    entity_id = _leftover_tracker(hass, entry, "wican_device_location")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert registry.async_get(entity_id) is None
    assert hass.states.get(entity_id) is None

    # A position after all: the tracker is made again, under the same unique id.
    entry.runtime_data.coordinator.handle_webhook_data(mock_gps_data)
    await hass.async_block_till_done()

    made = registry.async_get(entity_id)
    assert made is not None
    assert made.unique_id == f"{entry.entry_id}_device_tracker"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_NOT_HOME


async def test_leftover_tracker_stays_until_the_device_says_what_it_is(
    hass: HomeAssistant,
    hass_client,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An entry that has not heard from its device may be a WiCAN PRO: nothing is removed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Manual Pro",
        data={
            "host": "http://192.168.1.100",
            "webhook_id": "manual_pro_hook",
        },
        options=mock_config_entry.options,
        unique_id="manual_pro_unique",
    )
    entry.add_to_hass(hass)
    # The user gave the entity a name of their own.
    entity_id = _leftover_tracker(hass, entry, "my_car")
    assert entity_id == "device_tracker.my_car"

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(entity_id) is not None
    assert hass.states.get(entity_id) is None

    client = await hass_client()
    for voltage in ("12.5V", "12.6V"):
        resp = await client.post(
            "/api/webhook/manual_pro_hook",
            json={"status": {"hw_version": "WiCAN-PRO", "batt_voltage": voltage}},
        )
        assert resp.status in (200, 204)
        await hass.async_block_till_done()

    # The tracker of the PRO is the entity the user had, under its name.
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE
    assert hass.states.get("device_tracker.manual_pro_location") is None


async def test_tracker_of_a_device_that_reported_a_position_is_kept(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A position was reported once: the tracker is made at setup, whatever the profile says."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WiCAN Device",
        data={
            **mock_config_entry.data,
            "hw_version": "WiCAN-OBD",
            CONF_HAS_REPORTED_GPS: True,
        },
        options=mock_config_entry.options,
        unique_id=mock_config_entry.unique_id,
    )
    entry.add_to_hass(hass)
    entity_id = _leftover_tracker(hass, entry, "wican_device_location")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(entity_id) is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE
