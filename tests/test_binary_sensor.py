"""Test the WiCAN binary sensor platform."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from homeassistant.const import (
    CONF_WEBHOOK_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from custom_components.wican import param_loader
from custom_components.wican.const import DOMAIN

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)


async def test_binary_sensor_entities_created(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
) -> None:
    """Test binary sensor entities are created."""
    entity_registry = er.async_get(hass)

    # Check binary sensors exist
    ble_status = entity_registry.async_get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_status is not None
    assert ble_status.unique_id.endswith("_ble_status")

    ecu_status = entity_registry.async_get("binary_sensor.wican_device_ecu_online")
    assert ecu_status is not None
    assert ecu_status.unique_id.endswith("_ecu_status")


async def test_binary_sensor_states_update_from_webhook(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_webhook_data: dict,
    hass_client,
) -> None:
    """Test binary sensor states update when webhook data arrives."""
    entry = init_integration
    webhook_id = entry.data[CONF_WEBHOOK_ID]

    client = await hass_client()

    # Post webhook data
    await client.post(f"/api/webhook/{webhook_id}", json=mock_webhook_data)
    await hass.async_block_till_done()

    # Check binary sensor states
    ble_status_state = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_status_state is not None
    assert ble_status_state.state == STATE_OFF  # "Disabled" maps to off

    ecu_status_state = hass.states.get("binary_sensor.wican_device_ecu_online")
    assert ecu_status_state is not None
    assert ecu_status_state.state == STATE_ON  # "Online" maps to on


async def test_binary_sensor_bluetooth_on_off(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_webhook_data: dict,
    hass_client,
) -> None:
    """Test Bluetooth binary sensor on/off states."""
    import copy
    
    entry = init_integration
    webhook_id = entry.data[CONF_WEBHOOK_ID]

    client = await hass_client()

    # Test "enable" (lowercase, as per TRUE_STRINGS) -> ON
    data = copy.deepcopy(mock_webhook_data)
    data["status"]["ble_status"] = "enable"

    await client.post(f"/api/webhook/{webhook_id}", json=data)
    await hass.async_block_till_done()

    ble_state = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_state is not None
    assert ble_state.state == STATE_ON

    # Test "disable" -> OFF
    data = copy.deepcopy(mock_webhook_data)
    data["status"]["ble_status"] = "disable"

    await client.post(f"/api/webhook/{webhook_id}", json=data)
    await hass.async_block_till_done()

    ble_state = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_state is not None
    assert ble_state.state == STATE_OFF


async def test_binary_sensor_ecu_on_off(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_webhook_data: dict,
    hass_client,
) -> None:
    """Test ECU binary sensor on/off states."""
    entry = init_integration
    webhook_id = entry.data[CONF_WEBHOOK_ID]

    client = await hass_client()

    # Test "Online" -> ON
    data = mock_webhook_data.copy()
    data["status"]["ecu_status"] = "Online"

    await client.post(f"/api/webhook/{webhook_id}", json=data)
    await hass.async_block_till_done()

    ecu_state = hass.states.get("binary_sensor.wican_device_ecu_online")
    assert ecu_state.state == STATE_ON

    # Test "Offline" -> OFF
    data["status"]["ecu_status"] = "Offline"

    await client.post(f"/api/webhook/{webhook_id}", json=data)
    await hass.async_block_till_done()

    ecu_state = hass.states.get("binary_sensor.wican_device_ecu_online")
    assert ecu_state.state == STATE_OFF


async def test_binary_sensor_state_restoration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test binary sensor state is restored on startup."""
    # Store states before setup
    hass.states.async_set(
        "binary_sensor.wican_device_bluetooth_enabled",
        "on",
    )
    hass.states.async_set(
        "binary_sensor.wican_device_ecu_online",
        "off",
    )
    
    # Ensure state is written to restore state storage
    await hass.async_block_till_done()
    
    # Set up the integration - this should restore states
    mock_config_entry.add_to_hass(hass)
    
    with patch(
        "custom_components.wican.async_get_clientsession"
    ), patch(
        "custom_components.wican.MeatPiDataUpdateCoordinator.async_config_entry_first_refresh"
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    
    # Check that states were restored
    ble_status = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_status is not None
    assert ble_status.state == "on"
    
    ecu_status = hass.states.get("binary_sensor.wican_device_ecu_online")
    assert ecu_status is not None
    assert ecu_status.state == "off"


def test_is_true_status_with_non_string():
    """Test is_true_status with non-string values."""
    from custom_components.wican.binary_sensor import is_true_status
    
    # Test with integers
    assert is_true_status(1) is True
    assert is_true_status(0) is False
    
    # Test with boolean
    assert is_true_status(True) is True
    assert is_true_status(False) is False
    
    # Test with None
    assert is_true_status(None) is False
    
    # Test with list (any truthy value)
    assert is_true_status([1, 2]) is True
    assert is_true_status([]) is False


async def test_binary_sensor_state_restoration_with_none_initial(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test binary sensor state restoration when initial state is None."""
    mock_config_entry.add_to_hass(hass)
    
    # Pre-populate state registry with a saved state
    hass.states.async_set(
        "binary_sensor.wican_device_bluetooth_enabled",
        "on",
        {"restored": True}
    )
    
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    
    # State should be restored
    state = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert state is not None


async def test_binary_sensor_none_checks(hass: HomeAssistant, hass_client) -> None:
    """Test binary sensor handles None data gracefully."""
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
    
    # Trigger webhook with None status
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={"status": None}
    )
    await hass.async_block_till_done()
    
    # Trigger webhook with status but missing ble_status key
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={"status": {"other_key": "value"}}
    )
    await hass.async_block_till_done()
    
    # Verify entities exist and didn't crash
    state = hass.states.get("binary_sensor.wican_test_bluetooth_enabled")
    assert state is not None


@pytest.mark.parametrize(
    ("restored_state", "expected_state"),
    [
        (STATE_ON, STATE_ON),
        (STATE_OFF, STATE_OFF),
        (STATE_UNAVAILABLE, STATE_UNKNOWN),
        (STATE_UNKNOWN, STATE_UNKNOWN),
    ],
)
async def test_binary_sensor_restore_ignores_non_boolean_states(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    restored_state: str,
    expected_state: str,
) -> None:
    """Only on/off are restored; unavailable/unknown must not become off."""
    mock_restore_cache(
        hass,
        [
            State("binary_sensor.wican_device_bluetooth_enabled", restored_state),
            State("binary_sensor.wican_device_ecu_online", restored_state),
        ],
    )
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ble_state = hass.states.get("binary_sensor.wican_device_bluetooth_enabled")
    assert ble_state is not None
    assert ble_state.state == expected_state

    ecu_state = hass.states.get("binary_sensor.wican_device_ecu_online")
    assert ecu_state is not None
    assert ecu_state.state == expected_state


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (2.5, True),
        (0.0, False),
        (float("nan"), None),
        (float("inf"), None),
        ("1", True),
        ("0", False),
        ("true", True),
        ("OFF", False),
        ("connected", True),
        ("disconnected", False),
        ("1.5", True),
        ("0.0", False),
        ("nan", None),
        ("N/A", None),
        ("", None),
        (None, None),
        ({"nested": 1}, None),
        ([1], None),
    ],
)
def test_pid_value_to_is_on(raw_value, expected) -> None:
    """Binary PID value parsing handles scalars and rejects unusable inputs."""
    from custom_components.wican.binary_sensor import pid_value_to_is_on

    assert pid_value_to_is_on(raw_value) is expected


async def test_dynamic_binary_sensor_pids_lifecycle(
    hass: HomeAssistant,
    hass_client,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Binary PIDs are created on binary_sensor, persisted alongside sensors, and restored."""
    from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
    from homeassistant.core import State
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    from custom_components.wican.const import CONF_KEEP_LAST_VALUES

    mock_config_entry.add_to_hass(hass)
    # Seed a stale sensor-platform twin as an upgrade from an earlier release.
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mock_config_entry.entry_id}_pid_CHARGING",
        suggested_object_id="wican_device_charging",
        config_entry=mock_config_entry,
    )

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_client()
    webhook_id = mock_config_entry.data[CONF_WEBHOOK_ID]

    # V6 config-only push before any values arrive, plus non-dict & wrong-device dispatches.
    async_dispatcher_send(hass, DOMAIN, "other_webhook", {"autopid_data": {"CHARGING": 1}})
    async_dispatcher_send(hass, DOMAIN, webhook_id, "not-a-dict")
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={
            "config": {
                "pids": [
                    {
                        "parameters": [
                            {"name": "CHARGING", "class": "battery_charging"},
                            {"name": "IGNITION", "class": "not_a_real_class"},
                        ],
                    },
                ],
            },
        },
    )
    await hass.async_block_till_done()

    # First value push mixes binary PIDs and numeric PIDs.
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={
            "autopid_data": {
                "CHARGING": 1,
                "CHARGER_CONNECTED": "off",
                "READY": 1,
                "IGNITION": 0,
                "SOC": 80,
                "": 1,
            },
            "config": {
                "SOC": {"unit": "%", "class": "battery"},
                "IGNITION": {"class": "not_a_real_class"},
            },
        },
    )
    await hass.async_block_till_done()

    # Stale sensor twin was removed; binary PIDs live only on binary_sensor.
    assert reg.async_get_entity_id(
        "sensor", DOMAIN, f"{mock_config_entry.entry_id}_pid_CHARGING",
    ) is None
    assert hass.states.get("sensor.wican_device_soc") is not None

    charging = hass.states.get("binary_sensor.wican_device_charging")
    assert charging is not None
    assert charging.state == STATE_ON
    assert charging.attributes.get("device_class") == "battery_charging"

    plugged = hass.states.get("binary_sensor.wican_device_charger_connected")
    assert plugged is not None
    assert plugged.state == STATE_OFF
    assert plugged.attributes.get("device_class") == "plug"

    ready = hass.states.get("binary_sensor.wican_device_ready")
    assert ready is not None
    assert ready.state == STATE_ON
    assert ready.attributes.get("device_class") is None

    ignition = hass.states.get("binary_sensor.wican_device_ignition")
    assert ignition is not None
    assert ignition.state == STATE_OFF
    assert ignition.attributes.get("device_class") is None

    # Both sensor and binary_sensor PID keys are persisted together.
    stored_keys = set(mock_config_entry.data["pid_keys"])
    assert {"CHARGING", "CHARGER_CONNECTED", "READY", "IGNITION", "SOC"} <= stored_keys

    # Binary-only update flips CHARGING off; unusable value leaves it unchanged.
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={
            "autopid_data": {"CHARGING": 0},
            "config": {"CHARGING": {"class": "battery_charging"}},
        },
    )
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wican_device_charging").state == STATE_OFF

    await client.post(
        f"/api/webhook/{webhook_id}",
        json={"autopid_data": {"CHARGING": {"bad": True}}},
    )
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wican_device_charging").state == STATE_OFF

    # Config-only update after binary PIDs exist persists cleanly.
    await client.post(
        f"/api/webhook/{webhook_id}",
        json={"config": {"CHARGING": {"class": "battery_charging"}}},
    )
    await hass.async_block_till_done()

    # Going stale renders unavailable (and keep_last_values restores availability).
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.last_update_success = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wican_device_charging").state == STATE_UNAVAILABLE

    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={**mock_config_entry.options, CONF_KEEP_LAST_VALUES: True},
    )
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.wican_device_charging").state == STATE_OFF

    # Unload and re-setup restores persisted binary PIDs and skips unusable keys.
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    mock_restore_cache(
        hass,
        [
            State("binary_sensor.wican_device_charging", STATE_ON),
            State("binary_sensor.wican_device_ready", STATE_UNAVAILABLE),
        ],
    )
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={
            **mock_config_entry.data,
            "pid_keys": ["CHARGING", "READY", "SOC", ""],
        },
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("binary_sensor.wican_device_charging").state == STATE_ON
    assert hass.states.get("binary_sensor.wican_device_ready").state == STATE_UNKNOWN


async def test_dynamic_binary_sensor_pids_edge_cases(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Covers non-OBD skipping, cap enforcement, and direct callback edge cases."""
    from custom_components.wican.binary_sensor import (
        DYNAMIC_PID_BINARY_SENSORS,
        MeatPiPidBinarySensorEntity,
        _build_pid_binary_description,
    )
    from custom_components.wican.const import CONF_DEVICE_TYPE
    from custom_components.wican.devices import DEVICE_TYPE_ESPNETLINK
    from custom_components.wican.pid_config import KNOWN_PID_KEYS

    # Non-OBD product skips dynamic binary PID setup.
    netlink = MockConfigEntry(
        domain=DOMAIN,
        title="ESPNetlink",
        data={**mock_config_entry.data, CONF_DEVICE_TYPE: DEVICE_TYPE_ESPNETLINK},
        options=mock_config_entry.options,
        unique_id="espnetlink_bin_test",
    )
    netlink.add_to_hass(hass)
    assert await hass.config_entries.async_setup(netlink.entry_id)
    await hass.async_block_till_done()
    assert netlink.entry_id not in DYNAMIC_PID_BINARY_SENSORS

    # Cap enforcement during discovery and restore.
    capped = MockConfigEntry(
        domain=DOMAIN,
        title="Capped",
        data={
            **mock_config_entry.data,
            CONF_WEBHOOK_ID: "capped_bin_webhook_id",
            "pid_keys": ["CHARGING", "READY"],
        },
        options=mock_config_entry.options,
        unique_id="capped_bin_test",
    )
    capped.add_to_hass(hass)
    with patch("custom_components.wican.pid_config.MAX_DYNAMIC_PID_SENSORS", 1):
        assert await hass.config_entries.async_setup(capped.entry_id)
        await hass.async_block_till_done()
        assert len(KNOWN_PID_KEYS[capped.entry_id]) == 1

        # Push another binary PID while already at cap -> ignored cleanly.
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        async_dispatcher_send(
            hass,
            DOMAIN,
            capped.data[CONF_WEBHOOK_ID],
            {"autopid_data": {"PARK_BRAKE": 1}},
        )
        await hass.async_block_till_done()
        assert "PARK_BRAKE" not in DYNAMIC_PID_BINARY_SENSORS[capped.entry_id]

    # Backward-compatibility _async_handle_event no-op on dynamic binary entity.
    entity = MeatPiPidBinarySensorEntity(
        capped, "CHARGING", _build_pid_binary_description("CHARGING", "not-a-dict"),
    )
    entity._async_handle_event("wid", {})  # noqa: SLF001


async def test_a_name_that_is_no_longer_on_off_gets_its_sensor_back(
    hass: HomeAssistant,
    hass_client,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The way back: the sensor is made again and the binary sensor goes.

    The definitions in use decide what is on/off, and they change: a later
    params.json, or the release's own when the release-definitions option
    is switched on. A name that is a sensor again left its binary sensor in
    the entity registry with nothing providing it.
    """
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_client()
    webhook_id = mock_config_entry.data[CONF_WEBHOOK_ID]
    push = {"autopid_data": {"CHARGING": 1, "READY": 1, "SOC": 80}}
    await client.post(f"/api/webhook/{webhook_id}", json=push)
    await hass.async_block_till_done()

    reg = er.async_get(hass)
    unique_id = f"{mock_config_entry.entry_id}_pid_CHARGING"
    assert reg.async_get_entity_id("binary_sensor", DOMAIN, unique_id) is not None
    assert reg.async_get_entity_id("sensor", DOMAIN, unique_id) is None

    # The definitions change: CHARGING is a number again, READY stays on/off.
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    charging = dict(param_loader._PARAMS["CHARGING"])  # noqa: SLF001
    charging["settings"] = {**charging["settings"], "type": "sensor"}
    with (
        patch.dict(param_loader._PARAMS, {"CHARGING": charging}),  # noqa: SLF001
        patch(
            "custom_components.wican.async_update_params_from_github",
            return_value=None,
        ),
    ):
        # restored from the entry: the binary sensor goes at setup
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert reg.async_get_entity_id("binary_sensor", DOMAIN, unique_id) is None
        assert reg.async_get_entity_id("sensor", DOMAIN, unique_id) is not None
        await client.post(f"/api/webhook/{webhook_id}", json=push)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.wican_device_charging").state == "1"
        assert hass.states.get("binary_sensor.wican_device_charging") is None
        assert hass.states.get("binary_sensor.wican_device_ready").state == STATE_ON

        # first seen in a push: a name the entry did not keep
        reg.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{mock_config_entry.entry_id}_pid_FRESH",
            config_entry=mock_config_entry,
        )
        await client.post(
            f"/api/webhook/{webhook_id}", json={"autopid_data": {"FRESH": 3}},
        )
        await hass.async_block_till_done()
        assert reg.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{mock_config_entry.entry_id}_pid_FRESH",
        ) is None
        assert reg.async_get_entity_id(
            "sensor", DOMAIN, f"{mock_config_entry.entry_id}_pid_FRESH",
        ) is not None
