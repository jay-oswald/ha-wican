"""Test removing stale WiCAN devices."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wican import async_remove_config_entry_device
from custom_components.wican.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _device(
    hass: HomeAssistant, entry: MockConfigEntry, identifier: str,
) -> dr.DeviceEntry:
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, identifier)},
    )


async def test_current_adapter_device_cannot_be_removed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The device of the adapter the entry is bound to stays."""
    mock_config_entry.add_to_hass(hass)
    device = _device(hass, mock_config_entry, "test_device_123")

    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, device,
    )


async def test_replaced_adapter_device_can_be_removed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A device left behind by a replaced adapter can be removed."""
    mock_config_entry.add_to_hass(hass)
    device = _device(hass, mock_config_entry, "old_device_456")

    assert await async_remove_config_entry_device(
        hass, mock_config_entry, device,
    )


async def test_pre_device_id_placeholder_can_be_removed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The entry-id device made before the first webhook can be removed."""
    mock_config_entry.add_to_hass(hass)
    device = _device(hass, mock_config_entry, mock_config_entry.entry_id)

    assert await async_remove_config_entry_device(
        hass, mock_config_entry, device,
    )


async def test_entry_id_device_protected_until_device_id_known(
    hass: HomeAssistant,
) -> None:
    """Before the adapter reports a device_id, the entry-id device is current."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    device = _device(hass, entry, entry.entry_id)

    assert not await async_remove_config_entry_device(hass, entry, device)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set the entry up, its device out of reach."""
    with patch(
        "custom_components.wican._async_register_webhook_on_device",
        return_value=True,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_placeholder_takes_the_device_id_at_setup(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An entry that knows its device and still has the placeholder keeps one device.

    An earlier release learned the device's id at a push without touching
    the placeholder. At the next setup every entity registered under a
    second device and the placeholder stayed, empty. It takes the id before
    the platforms register now: the same registry entry, with what the user
    gave it.
    """
    mock_config_entry.add_to_hass(hass)
    garage = ar.async_get(hass).async_create("Garage")
    placeholder = _device(hass, mock_config_entry, mock_config_entry.entry_id)
    dr.async_get(hass).async_update_device(
        placeholder.id, area_id=garage.id, name_by_user="My car",
    )

    await _setup(hass, mock_config_entry)

    devices = dr.async_entries_for_config_entry(
        dr.async_get(hass), mock_config_entry.entry_id,
    )
    assert [device.id for device in devices] == [placeholder.id]
    assert devices[0].identifiers == {(DOMAIN, "test_device_123")}
    assert devices[0].serial_number == "test_device_123"
    assert devices[0].area_id == garage.id
    assert devices[0].name_by_user == "My car"
    assert er.async_entries_for_device(er.async_get(hass), placeholder.id)


async def test_empty_placeholder_of_a_split_entry_is_removed_at_setup(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The placeholder beside the device's own entry goes, its area does not.

    The entry an earlier release left with two devices: the placeholder the
    user gave an area and a name when the entry was added, and the device
    named by the adapter's id that every entity registers under.
    """
    mock_config_entry.add_to_hass(hass)
    garage = ar.async_get(hass).async_create("Garage")
    registry = dr.async_get(hass)
    placeholder = _device(hass, mock_config_entry, mock_config_entry.entry_id)
    registry.async_update_device(
        placeholder.id, area_id=garage.id, name_by_user="My car", labels={"cars"},
    )
    device = _device(hass, mock_config_entry, "test_device_123")

    await _setup(hass, mock_config_entry)

    devices = dr.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    assert [entry.id for entry in devices] == [device.id]
    assert registry.async_get(placeholder.id) is None
    assert devices[0].area_id == garage.id
    assert devices[0].name_by_user == "My car"
    assert devices[0].labels == {"cars"}


async def test_removed_placeholder_does_not_overwrite_the_device(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """What the user gave the device that stays is not replaced."""
    mock_config_entry.add_to_hass(hass)
    areas = ar.async_get(hass)
    garage = areas.async_create("Garage")
    drive = areas.async_create("Drive")
    registry = dr.async_get(hass)
    placeholder = _device(hass, mock_config_entry, mock_config_entry.entry_id)
    registry.async_update_device(
        placeholder.id, area_id=garage.id, name_by_user="First", labels={"old"},
    )
    device = _device(hass, mock_config_entry, "test_device_123")
    registry.async_update_device(
        device.id, area_id=drive.id, name_by_user="Second", labels={"new"},
    )

    await _setup(hass, mock_config_entry)

    devices = dr.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    assert [entry.id for entry in devices] == [device.id]
    assert devices[0].area_id == drive.id
    assert devices[0].name_by_user == "Second"
    assert devices[0].labels == {"new"}


async def test_placeholder_with_an_entity_is_kept(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A placeholder that still has an entity on it is left alone."""
    mock_config_entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    placeholder = _device(hass, mock_config_entry, mock_config_entry.entry_id)
    device = _device(hass, mock_config_entry, "test_device_123")
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "of_no_platform",
        config_entry=mock_config_entry,
        device_id=placeholder.id,
    )

    await _setup(hass, mock_config_entry)

    devices = dr.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    assert {entry.id for entry in devices} == {placeholder.id, device.id}


async def test_entry_without_a_device_id_keeps_its_placeholder(
    hass: HomeAssistant,
) -> None:
    """Before the adapter said its id, the placeholder is the device."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Manual Car",
        data={"webhook_id": "placeholder_hook", "host": "http://192.168.1.50"},
        unique_id="http://192.168.1.50",
    )
    entry.add_to_hass(hass)

    await _setup(hass, entry)

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].identifiers == {(DOMAIN, entry.entry_id)}
