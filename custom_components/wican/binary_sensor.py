"""Binary sensor platform for WiCAN integration."""

from __future__ import annotations

import logging
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import STATE_OFF, STATE_ON, EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity

from .attributes import (
    BINARY_SENSOR_DESCRIPTIONS,
    MeatPiBinarySensorEntityDescription,
    get_sensor_attributes,
)
from .const import DOMAIN
from .entity import MeatPiEntity
from .param_loader import get_param_device_class, get_param_icon, is_binary_sensor
from .pid_config import (
    PID_CONFIG_TABLES,
    cleanup_entry_pid_state,
    get_pid_config_tables,
    is_usable_pid_key,
    persist_pid_entities,
    register_pid_key,
)

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0

TRUE_STRINGS = {"enable", "true", "online"}
_PID_TRUE_STRINGS = frozenset(
    {"1", "true", "on", "yes", "enable", "enabled", "online", "active", "connected", "open"},
)
_PID_FALSE_STRINGS = frozenset(
    {"0", "false", "off", "no", "disable", "disabled", "offline", "inactive", "disconnected", "closed"},
)

DYNAMIC_PID_BINARY_SENSORS: dict[str, dict[str, MeatPiPidBinarySensorEntity]] = {}


def is_true_status(value: Any) -> bool:
    """Interpret the device's truthy strings/scalars as a boolean."""
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)


def _str_to_is_on(value: str) -> bool | None:
    """Parse a string binary PID value into True/False, or None if unusable."""
    normalized = value.strip().lower()
    if normalized in _PID_TRUE_STRINGS:
        return True
    if normalized in _PID_FALSE_STRINGS:
        return False
    try:
        numeric = float(normalized)
    except ValueError:
        return None
    return None if not isfinite(numeric) else numeric != 0.0


def pid_value_to_is_on(value: Any) -> bool | None:
    """Parse a dynamic binary PID value into True/False, or None if unusable."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return None if not isfinite(value) else value != 0
    if isinstance(value, str):
        return _str_to_is_on(value)
    return None


def _normalize_binary_device_class(
    config_class: Any,
    pid_key: str,
) -> BinarySensorDeviceClass | None:
    """Resolve and validate a BinarySensorDeviceClass for a binary PID."""
    raw = config_class.strip().lower() if isinstance(config_class, str) else ""
    if raw in ("", "none"):
        raw = (get_param_device_class(pid_key) or "").strip().lower()
    if not raw:
        return None
    try:
        return BinarySensorDeviceClass(raw)
    except ValueError:
        return None


def _build_pid_binary_description(
    pid_key: str,
    config: Any,
) -> MeatPiBinarySensorEntityDescription:
    """Build the entity description for a dynamic binary PID sensor."""
    cfg = config if isinstance(config, dict) else {}
    device_class = _normalize_binary_device_class(cfg.get("class"), pid_key)
    icon = get_param_icon(pid_key, device_class.value if device_class else None)
    return MeatPiBinarySensorEntityDescription(
        key=pid_key,
        name=pid_key,
        device_class=device_class,
        icon=icon,
        entity_category=EntityCategory.DIAGNOSTIC,
    )


def _remove_stale_sensor_twin(
    hass: HomeAssistant,
    entry_id: str,
    pid_key: str,
) -> None:
    """Remove an older sensor-platform twin when a PID moves to binary_sensor."""
    registry = er.async_get(hass)
    stale_id = registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, f"{entry_id}_pid_{pid_key}",
    )
    if stale_id is not None:
        registry.async_remove(stale_id)


def _discover_new_binary_pid_entities(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    entities: dict[str, MeatPiPidBinarySensorEntity],
    pid_data: dict[str, Any],
    pid_config: dict[str, Any],
) -> list[MeatPiPidBinarySensorEntity]:
    """Create entities for newly seen binary PIDs."""
    new_entities: list[MeatPiPidBinarySensorEntity] = []
    for pid_key in pid_data:
        if pid_key in entities or not is_usable_pid_key(pid_key) or not is_binary_sensor(pid_key):
            continue
        if not register_pid_key(config_entry.entry_id, pid_key):
            break
        _remove_stale_sensor_twin(hass, config_entry.entry_id, pid_key)
        description = _build_pid_binary_description(pid_key, pid_config.get(pid_key, {}))
        entity = MeatPiPidBinarySensorEntity(config_entry, pid_key, description)
        entities[pid_key] = entity
        new_entities.append(entity)
    return new_entities


def _restore_binary_pid_entities(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    entities: dict[str, MeatPiPidBinarySensorEntity],
) -> list[MeatPiPidBinarySensorEntity]:
    """Build previously persisted dynamic binary PID entities for setup."""
    entry_id = config_entry.entry_id
    raw_keys = config_entry.data.get("pid_keys", [])
    pid_keys = raw_keys if isinstance(raw_keys, list) else []
    raw_config = config_entry.data.get("config", {})
    pid_config = raw_config if isinstance(raw_config, dict) else {}

    restored: list[MeatPiPidBinarySensorEntity] = []
    for pid_key in pid_keys:
        if (
            not is_usable_pid_key(pid_key)
            or not is_binary_sensor(pid_key)
            or not register_pid_key(entry_id, pid_key)
        ):
            continue
        _remove_stale_sensor_twin(hass, entry_id, pid_key)
        description = _build_pid_binary_description(pid_key, pid_config.get(pid_key, {}))
        entity = MeatPiPidBinarySensorEntity(config_entry, pid_key, description)
        entities[pid_key] = entity
        restored.append(entity)
    return restored


def _setup_dynamic_binary_pids(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Restore persisted binary PIDs and listen for newly reported ones."""
    entry_id = config_entry.entry_id
    entry_entities: dict[str, MeatPiPidBinarySensorEntity] = {}
    DYNAMIC_PID_BINARY_SENSORS[entry_id] = entry_entities
    get_pid_config_tables(entry_id)

    def _cleanup() -> None:
        DYNAMIC_PID_BINARY_SENSORS.pop(entry_id, None)
        cleanup_entry_pid_state(entry_id)

    config_entry.async_on_unload(_cleanup)

    restored = _restore_binary_pid_entities(hass, config_entry, entry_entities)
    if restored:
        async_add_entities(restored)

    async def _async_process_pid_update(data: dict[str, Any]) -> None:
        entities = DYNAMIC_PID_BINARY_SENSORS.get(entry_id)
        tables = PID_CONFIG_TABLES.get(entry_id)
        if not isinstance(data, dict) or entities is None or tables is None:
            return
        config_pushed = tables.update(data.get("config"))
        raw_pid_data = data.get("autopid_data")
        pid_data = raw_pid_data if isinstance(raw_pid_data, dict) else {}
        if not pid_data and not (config_pushed and entities):
            return
        merged_config = tables.sensors()
        new_entities = _discover_new_binary_pid_entities(
            hass, config_entry, entities, pid_data, merged_config,
        )
        if new_entities:
            async_add_entities(new_entities)
        if new_entities or (config_pushed and entities):
            persist_pid_entities(hass, config_entry, merged_config)

    @callback
    def handle_pid_update(webhook_id: str, data: dict[str, Any]) -> None:
        if webhook_id != config_entry.runtime_data.webhook_id:
            return
        hass.async_create_task(_async_process_pid_update(data))

    config_entry.async_on_unload(
        async_dispatcher_connect(hass, DOMAIN, handle_pid_update),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensor platform."""
    profile = config_entry.runtime_data.device_profile
    async_add_entities(
        [
            MeatPiBinarySensorEntity(config_entry, description)
            for description in BINARY_SENSOR_DESCRIPTIONS
            if profile.supports_obd_pids or not description.requires_obd
        ]
        + [MeatPiConnectedBinarySensorEntity(config_entry)],
    )
    if profile.supports_obd_pids:
        _setup_dynamic_binary_pids(hass, config_entry, async_add_entities)

class MeatPiBinarySensorEntity(MeatPiEntity, BinarySensorEntity, RestoreEntity):
    """A binary sensor entity."""

    __slots__ = ("_attr_extra_state_attributes", "_attr_is_on")

    entity_description: MeatPiBinarySensorEntityDescription

    def __init__(
        self,
        config_entry: MeatPiConfigEntry,
        entity_description: MeatPiBinarySensorEntityDescription,
    ) -> None:
        super().__init__(config_entry, entity_description)
        self._attr_unique_id = f"{config_entry.entry_id}_{entity_description.key}"
        self._attr_is_on = None
        self._attr_extra_state_attributes = {}

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        key = self.entity_description.key
        data = self.coordinator.data or {}
        status = data.get("status", {})
        if not isinstance(status, dict):
            status = {}

        # If key not present, don't change state. Availability handled below.
        # A non-scalar value (nested object/array from a glitching device)
        # says nothing about on/off, so keep the last known state.
        if key in status and isinstance(status[key], (str, bool, int, float)):
            self._attr_is_on = is_true_status(status[key])
            self._attr_extra_state_attributes = get_sensor_attributes(
                self.entity_description, data,
            )

        # Availability: if we have a status dict, entity is available; if device stopped pushing,
        # HA will keep last state, but we still emit state writes on updates to ensure logbook records.
        # Write state to Home Assistant.
        self.async_write_ha_state()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (backward compatibility)."""
        # Coordinator update will trigger _handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Restore entity state."""
        # Restore last known state so logbook has a baseline before first push
        last_state = await self.async_get_last_state()
        if last_state is not None and self._attr_is_on is None:
            self._attr_is_on = last_state.state == "on"
        await super().async_added_to_hass()


class MeatPiConnectedBinarySensorEntity(MeatPiEntity, BinarySensorEntity):
    """Whether the device is currently pushing data.

    Always available, like Last seen: it is the one entity that says the
    device is away, which matters most with the keep-last-values option
    on, when the readings stay on their last value instead of going
    unavailable. Unknown until the device has been heard from at all.
    """

    __slots__ = ()

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiBinarySensorEntityDescription(
                key="connected",
                translation_key="connected",
                device_class=BinarySensorDeviceClass.CONNECTIVITY,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )

    @property
    def available(self) -> bool:
        """Stay available while the device is away: that is what it reports."""
        return True

    @property
    def is_on(self) -> bool | None:
        """Return whether pushes are arriving (None before the first one)."""
        return self.coordinator.device_online

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the coordinator)."""


class MeatPiPidBinarySensorEntity(MeatPiEntity, BinarySensorEntity, RestoreEntity):
    """Dynamic binary sensor entity for boolean OBD-II / vehicle-profile PIDs."""

    __slots__ = ("_attr_is_on", "_pid_key")

    entity_description: MeatPiBinarySensorEntityDescription
    _keeps_last_value = True

    def __init__(
        self,
        config_entry: MeatPiConfigEntry,
        pid_key: str,
        entity_description: MeatPiBinarySensorEntityDescription,
    ) -> None:
        super().__init__(config_entry, entity_description)
        self._pid_key = pid_key
        self._attr_unique_id = f"{config_entry.entry_id}_pid_{pid_key}"
        self._attr_is_on = None

    def _apply_from_coordinator(self) -> None:
        """Update _attr_is_on from current coordinator autopid_data when valid."""
        data = self.coordinator.data or {}
        pid_data = data.get("autopid_data")
        if isinstance(pid_data, dict) and self._pid_key in pid_data:
            parsed = pid_value_to_is_on(pid_data[self._pid_key])
            if parsed is not None:
                self._attr_is_on = parsed

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._apply_from_coordinator()
        # Always write, even when absent from the push, so staleness and
        # keep_last_values option flips render immediately.
        self.async_write_ha_state()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this entity follows the coordinator)."""

    async def async_added_to_hass(self) -> None:
        """Restore on/off state and seed from current coordinator data."""
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state in (STATE_ON, STATE_OFF):
            self._attr_is_on = last_state.state == STATE_ON
        self._apply_from_coordinator()
        await super().async_added_to_hass()
