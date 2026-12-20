"""Sensor platform for WiCAN integration."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import logging
from math import isfinite
import re
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
    NON_NUMERIC_DEVICE_CLASSES,
)
from homeassistant.const import ATTR_VOLTAGE, EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from .attributes import SENSOR_DESCRIPTIONS, MeatPiSensorEntityDescription, get_sensor_attributes
from .const import (
    BATTERY_LOW_TIME_KEY,
    BATTERY_PROTECT_TIME_KEY,
    DOMAIN,
    DTC_CODE_MAX_LENGTH,
    DTC_MAX_CODES,
    LAST_SEEN_KEY,
    MAX_DYNAMIC_PID_SENSORS,
    MAX_PID_CONFIG_FIELD_LENGTH,
    PID_VALUE_DECIMALS,
    SIGNAL_CAPABILITIES_UPDATED,
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_KEY,
    SLEEP_STATES,
    TROUBLE_CODES_KEY,
)
from .dtc import TroubleCode
from .entity import MeatPiEntity, async_add_once_reported
from .param_loader import (
    get_param_device_class,
    get_param_icon,
    get_param_state_class,
    get_param_unit,
    infer_device_class_from_unit,
    is_binary_sensor,
    is_valid_class_unit_combo,
    is_valid_device_class,
)
from .pid_config import (
    PID_CONFIG_TABLES,
    cleanup_entry_pid_state,
    get_pid_config_tables,
    home_assistant_unit,
    is_usable_pid_key as _is_usable_pid_key,
    persist_pid_entities,
    register_pid_key,
    trimmed_pid_config as _trimmed_pid_config,  # noqa: F401
)
from .sleep import sleep_state

if TYPE_CHECKING:
    from typing import Final

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry
    from .devices import CatalogSensorDef

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0

# Known stored-energy level PIDs (remaining/usable pack capacity, which can
# decrease as the vehicle drives). Home Assistant requires ENERGY_STORAGE
# rather than ENERGY for measurement-style energy sensors.
_ENERGY_LEVEL_PIDS: Final[frozenset[str]] = frozenset(
    {"HV_CAPACITY_KWH", "HV_CAPACITY_R", "HV_KWH_R"},
)

# How many decimals to display, per device class. Unit conversions (km -> mi,
# °C -> °F) run after native_value rounding, and integral doubles lose their
# fraction in firmware JSON (345 vs 345.00 V). Voltage keeps three decimals:
# the cells of a traction battery differ by millivolts (3.845 V beside
# 3.851 V), and three is what a PID value keeps (PID_VALUE_DECIMALS). Sensors
# without a device class are left alone because units like rpm or cell
# indices have no sensible blanket default.
_DEFAULT_PRECISION: Final[dict[SensorDeviceClass, int]] = {
    SensorDeviceClass.ATMOSPHERIC_PRESSURE: 0,
    SensorDeviceClass.BATTERY: 1,
    SensorDeviceClass.CURRENT: 1,
    SensorDeviceClass.DISTANCE: 1,
    SensorDeviceClass.DURATION: 0,
    SensorDeviceClass.ENERGY: 2,
    SensorDeviceClass.ENERGY_STORAGE: 2,
    SensorDeviceClass.FREQUENCY: 0,
    SensorDeviceClass.POWER: 2,
    SensorDeviceClass.POWER_FACTOR: 1,
    SensorDeviceClass.PRESSURE: 0,
    SensorDeviceClass.SPEED: 0,
    SensorDeviceClass.TEMPERATURE: 1,
    SensorDeviceClass.VOLTAGE: 3,
}


def _get_pid_precision(device_class: SensorDeviceClass | None) -> int | None:
    """Return suggested display precision for a PID sensor's device class."""
    if device_class is None:
        return None
    return _DEFAULT_PRECISION.get(device_class)


def _get_pid_unit(pid_key: str, config_unit: str | None = None) -> str | None:
    """Determine the appropriate unit for a PID sensor.

    Priority order:
    1. Config unit from device (if valid/non-empty)
    2. Fallback from params.json lookup

    This ensures consistent units even if device sometimes sends None.

    Args:
        pid_key: The PID sensor key/name from the device.
        config_unit: Unit from device config (may be None/empty/"none").

    Returns:
        Unit string (e.g., "km/h", "°C") or None if no match.
    """
    # Only a sanely sized string can be a unit; a glitching device may send
    # nested objects or huge blobs here, which would break entity creation.
    if not isinstance(config_unit, str) or len(config_unit) > MAX_PID_CONFIG_FIELD_LENGTH:
        config_unit = None

    # Normalize "none" and empty string to actual None
    if config_unit in ("none", ""):
        config_unit = None

    # If device provided a valid unit, use it
    if config_unit is not None:
        return config_unit

    # Fallback to params.json lookup
    return get_param_unit(pid_key)


def _get_pid_icon(
    pid_key: str,
    device_class: SensorDeviceClass | None,
) -> str:
    """Determine the appropriate icon for a PID sensor.

    Args:
        pid_key: The PID sensor key/name from the device.
        device_class: The resolved SensorDeviceClass, if any.

    Returns:
        MDI icon string (e.g., "mdi:engine").
    """
    device_class_str = None
    if device_class is not None:
        device_class_str = device_class.value if isinstance(device_class, SensorDeviceClass) else str(device_class)
    return get_param_icon(pid_key, device_class_str)


def _class_with_a_unit_of_its_own(
    device_class: str | SensorDeviceClass | None,
    unit: str | None,
    pid_key: str | None,
) -> SensorDeviceClass | None:
    """Return the class when Home Assistant takes it with this unit.

    Home Assistant's own table has the last word. A class with a unit it
    does not list for that class, or with no unit where the class wants
    one, is a warning in its log at the sensor's first state (the
    firmware's standard PID table has such pairs: a ratio as gas, a
    percentage as volume_storage).
    """
    if not isinstance(device_class, SensorDeviceClass):
        return None
    allowed_units = DEVICE_CLASS_UNITS.get(device_class)
    if allowed_units is not None and unit not in allowed_units:
        _LOGGER.debug(
            "Home Assistant does not take %s with the unit %r for %s, dropping device_class",
            device_class.value, unit, pid_key or "sensor",
        )
        return None
    return device_class


def _reclassify_battery_class(
    device_class: str | SensorDeviceClass | None,
    unit: str | None,
) -> str | SensorDeviceClass | None:
    """Reclassify an overloaded 'battery' device class using the sensor's unit."""
    is_battery = device_class is SensorDeviceClass.BATTERY or (
        isinstance(device_class, str) and device_class.strip().lower() == "battery"
    )
    if is_battery and unit and unit.strip() != "%":
        return infer_device_class_from_unit(unit)
    return device_class


def _resolve_energy_device_class(
    device_class: SensorDeviceClass | None,
    pid_key: str | None,
) -> SensorDeviceClass | None:
    """Map stored-energy level PIDs from ENERGY to ENERGY_STORAGE."""
    if (
        device_class is SensorDeviceClass.ENERGY
        and pid_key
        and pid_key.upper() in _ENERGY_LEVEL_PIDS
    ):
        return SensorDeviceClass.ENERGY_STORAGE
    return device_class


def _get_pid_state_class(
    device_class: SensorDeviceClass | None,
    pid_key: str,
) -> SensorStateClass | None:
    """Determine the state_class for a PID sensor once proven numeric.

    A number without a unit and without a class (the number of the cell
    with the lowest voltage, a count) is a measurement like any other. Home
    Assistant keeps statistics for a sensor that had a state class, and on
    an install that has them a sensor that lost it is a repair issue of the
    recorder ("no longer has a state class"), one for every such sensor.
    """
    if device_class in NON_NUMERIC_DEVICE_CLASSES:
        return None
    hint = (
        SensorStateClass.TOTAL_INCREASING
        if get_param_state_class(pid_key) == "total_increasing"
        else None
    )
    if hint is not None:
        allowed = (
            DEVICE_CLASS_STATE_CLASSES.get(device_class)
            if device_class is not None
            else None
        )
        if allowed is None or hint in allowed:
            return hint
    return SensorStateClass.MEASUREMENT


def _normalize_device_class(
    device_class: str | SensorDeviceClass | None,
    unit: str | None,
    pid_key: str | None = None,
) -> SensorDeviceClass | None:
    """Convert and validate device_class, filtering invalid combinations.

    Handles multiple validation scenarios:
    1. Invalid/unknown device class strings → None
    2. Mismatched class+unit combinations (e.g., speed+rpm) → None
    3. Fallback to params.json if no class provided

    Args:
        device_class: Device class from config (string or enum).
        unit: Unit of measurement for validation.
        pid_key: Optional PID key for fallback lookup.

    Returns:
        Valid SensorDeviceClass enum or None.
    """
    # Handle "none" and empty strings as None
    if isinstance(device_class, str) and device_class.strip().lower() in ("", "none"):
        device_class = None

    # Anything other than a string/enum class is device garbage.
    if device_class is not None and not isinstance(device_class, (str, SensorDeviceClass)):
        _LOGGER.debug(
            "Ignoring non-string device class %r for %s",
            device_class, pid_key or "sensor",
        )
        device_class = None

    # Firmware vehicle profiles reuse "battery" for any battery-related reading
    # (such as cell voltages in V or capacity in Ah), whereas HA's battery
    # class only accepts "%". Reclassify from the unit before params.json fallback.
    device_class = _reclassify_battery_class(device_class, unit)

    # Try to get fallback from params.json if no class provided
    if device_class is None and pid_key:
        device_class = get_param_device_class(pid_key)

    # Validate the device class is known to Home Assistant
    if isinstance(device_class, str):
        if not is_valid_device_class(device_class):
            _LOGGER.debug(
                "Invalid device class '%s' for %s, ignoring",
                device_class, pid_key or "sensor",
            )
            return None
        try:
            device_class = SensorDeviceClass(device_class)
        except ValueError:
            _LOGGER.debug(
                "Unknown SensorDeviceClass '%s' for %s, ignoring",
                device_class, pid_key or "sensor",
            )
            return None

    device_class = _resolve_energy_device_class(device_class, pid_key)

    # A WiCAN device only ever reports JSON scalars, so device classes whose
    # state must be a datetime/date/enum can never be satisfied and would make
    # Home Assistant reject every state write for the sensor.
    if device_class in NON_NUMERIC_DEVICE_CLASSES:
        _LOGGER.debug(
            "Dropping unsupported device class '%s' for %s",
            device_class, pid_key or "sensor",
        )
        return None

    # Validate class+unit combination
    if device_class is not None and unit is not None:
        dc_str = device_class.value if isinstance(device_class, SensorDeviceClass) else str(device_class)
        if not is_valid_class_unit_combo(dc_str, unit):
            _LOGGER.debug(
                "Invalid device_class+unit combo: %s + %s for %s, dropping device_class",
                dc_str, unit, pid_key or "sensor",
            )
            return None

    return _class_with_a_unit_of_its_own(device_class, unit, pid_key)


# High-cardinality / verbose PID keys that should be created disabled by default
# so they don't flood the entity registry. Users can enable individually.
# Examples: per-cell HV battery voltages (HV_C_V_001 .. HV_C_V_188) and any
# other explicitly per-cell metrics.
_HIGH_VOLUME_PID_PATTERN = re.compile(
    r"^HV_C_(V|D)_\d+$",  # per-cell voltage / deterioration
)


def _pid_enabled_by_default(pid_key: str) -> bool:
    """Return False for high-volume PID sensors so they default to disabled."""
    return _HIGH_VOLUME_PID_PATTERN.match(pid_key) is None


def _build_pid_entity_description(
    pid_key: str,
    config: Any,
) -> MeatPiSensorEntityDescription:
    """Build the entity description for a PID sensor from device config."""
    if not isinstance(config, dict):
        config = {}
    # Use _get_pid_unit with config unit for consistent fallback handling.
    # The stored unit stays as the device spelled it; the sensor gets
    # Home Assistant's spelling ("degC" is its "°C").
    unit = home_assistant_unit(_get_pid_unit(pid_key, config.get("unit")))
    device_class = _normalize_device_class(config.get("class"), unit, pid_key)
    state_class = _get_pid_state_class(device_class, pid_key)
    icon = _get_pid_icon(pid_key, device_class)
    # Drop any device_class that does not accept the resolved state_class.
    # Unknown PIDs tagged "energy" or "volume" stay MEASUREMENT and drop their
    # device_class (so decreasing levels never look like resetting counters),
    # while explicit lifetime counters like KWH_CHARGED keep ENERGY with
    # TOTAL_INCREASING.
    if device_class is not None and state_class is not None:
        state_classes = DEVICE_CLASS_STATE_CLASSES.get(device_class)
        if state_classes is not None and state_class not in state_classes:
            _LOGGER.debug(
                "Home Assistant does not take %s with state_class %s, dropping device_class for %s",
                device_class.value, state_class.value, pid_key,
            )
            device_class = None

    precision = _get_pid_precision(device_class)

    _LOGGER.debug(
        "PID sensor %s described with unit=%s, device_class=%s, state_class=%s, icon=%s",
        pid_key, unit, device_class, state_class, icon,
    )

    return MeatPiSensorEntityDescription(
        key=pid_key,
        name=pid_key,
        device_class=device_class,
        native_unit_of_measurement=unit,
        state_class=state_class,
        suggested_display_precision=precision,
        icon=icon,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=_pid_enabled_by_default(pid_key),
    )


def _coerce_numeric_value(value: Any) -> int | float | None:
    """Coerce a normalized value into a finite number, or None.

    Mirrors the conversion Home Assistant's sensor platform applies to the
    state of a sensor that declares a device class, state class, or unit —
    where a non-numeric or non-finite value raises and breaks the state
    write — so we can drop such values gracefully instead.
    """
    if isinstance(value, bool):
        # bool is an int subclass but is never a legitimate measurement.
        return None
    if isinstance(value, (int, float)):
        return value if isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, str):
        try:
            numeric: int | float = (
                int(value)
                if "." not in value and "e" not in value.lower()
                else float(value)
            )
        except ValueError:
            return None
        return numeric if isfinite(numeric) else None
    return None


DYNAMIC_PID_SENSORS: dict[str, dict[str, MeatPiPidSensorEntity]] = {}

# The fix's coordinates are sensors too, and every decimal of a degree
# counts (the fifth is a metre).
_UNROUNDED_PID_KEYS: frozenset[str] = frozenset({"gps_latitude", "gps_longitude"})

# Entries that have already logged the dynamic-PID cap warning.
_PID_CAP_WARNED: set[str] = set()


def _warn_pid_cap_once(entry_id: str) -> None:
    """Warn (once per entry) that the dynamic PID limit was reached."""
    if entry_id in _PID_CAP_WARNED:
        return
    _PID_CAP_WARNED.add(entry_id)
    _LOGGER.warning(
        "Device reported more than %d distinct PIDs; ignoring new ones. "
        "A healthy vehicle never has this many - check the device configuration",
        MAX_DYNAMIC_PID_SENSORS,
    )


def _remove_stale_binary_twin(
    hass: HomeAssistant,
    entry_id: str,
    pid_key: str,
) -> None:
    """Remove the binary sensor of a name that is a sensor again.

    The way back of binary_sensor._remove_stale_sensor_twin: a name that the
    definitions in use no longer mark as on/off (a later params.json, or the
    release's own with the release-definitions option on) gets its sensor
    back, and the binary sensor it had would stay in the entity registry
    with nothing providing it.
    """
    registry = er.async_get(hass)
    stale_id = registry.async_get_entity_id(
        Platform.BINARY_SENSOR, DOMAIN, f"{entry_id}_pid_{pid_key}",
    )
    if stale_id is not None:
        registry.async_remove(stale_id)


def _discover_new_pid_entities(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    sensors: dict[str, MeatPiPidSensorEntity],
    pid_data: dict[str, Any],
    pid_config: dict[str, Any],
) -> list[MeatPiPidSensorEntity]:
    """Create entities for PID keys not seen before, respecting the cap."""
    new_entities: list[MeatPiPidSensorEntity] = []
    for pid_key in pid_data:
        if pid_key in sensors or is_binary_sensor(pid_key):
            continue
        if not _is_usable_pid_key(pid_key):
            _LOGGER.debug("Ignoring unusable PID key from device: %r", pid_key)
            continue
        if not register_pid_key(
            config_entry.entry_id, pid_key, limit=MAX_DYNAMIC_PID_SENSORS,
        ):
            _warn_pid_cap_once(config_entry.entry_id)
            break
        _remove_stale_binary_twin(hass, config_entry.entry_id, pid_key)
        entity_description = _build_pid_entity_description(
            pid_key, pid_config.get(pid_key, {}),
        )
        entity = MeatPiPidSensorEntity(config_entry, pid_key, entity_description)
        new_entities.append(entity)
        sensors[pid_key] = entity
    return new_entities


def _restore_pid_entities(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
) -> list[MeatPiPidSensorEntity]:
    """Build the PID sensors the entry kept, for setup."""
    pid_keys = config_entry.data.get("pid_keys", [])
    if not isinstance(pid_keys, list):
        _LOGGER.warning("Stored pid_keys is not a list; skipping PID restore")
        pid_keys = []
    pid_config = config_entry.data.get("config", {})
    if not isinstance(pid_config, dict):
        pid_config = {}
    restored_entities: list[MeatPiPidSensorEntity] = []
    for pid_key in pid_keys:
        if not _is_usable_pid_key(pid_key):
            _LOGGER.debug("Skipping unusable stored PID key: %r", pid_key)
            continue
        if is_binary_sensor(pid_key) or not register_pid_key(config_entry.entry_id, pid_key):
            continue
        _remove_stale_binary_twin(hass, config_entry.entry_id, pid_key)
        entity_description = _build_pid_entity_description(
            pid_key, pid_config.get(pid_key, {}),
        )
        entity = MeatPiPidSensorEntity(config_entry, pid_key, entity_description)
        DYNAMIC_PID_SENSORS[config_entry.entry_id][pid_key] = entity
        restored_entities.append(entity)
    return restored_entities


def _build_catalog_sensor_description(
    definition: CatalogSensorDef,
) -> MeatPiSensorEntityDescription:
    """Build an entity description from a catalog sensor definition.

    Catalog fields are data from a remote document: the device class and
    unit go through the same validation the dynamic PID sensors use, so a
    bad catalog entry degrades to a plain sensor instead of a broken one.
    """
    unit = definition.unit
    if unit is not None and len(unit) > MAX_PID_CONFIG_FIELD_LENGTH:
        unit = None
    device_class = _normalize_device_class(definition.device_class, unit)
    return MeatPiSensorEntityDescription(
        key=definition.key,
        name=definition.name,
        device_class=device_class,
        native_unit_of_measurement=unit,
        icon=definition.icon,
        entity_category=(
            EntityCategory.DIAGNOSTIC if definition.diagnostic else None
        ),
    )


@callback
def _async_setup_sleep_sensor(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the Sleep state sensor to a device that reports its sleep.

    It belongs to a device that says in its pushes what it is about to do
    about sleep (firmware 6.0.0-beta.17): added at that device's first
    push, and at once for an entry that had it before. A device on older
    firmware never gets a sensor without a value.
    """
    coordinator = config_entry.runtime_data.coordinator
    known = (
        er.async_get(hass).async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{config_entry.entry_id}_{SLEEP_STATE_KEY}",
        )
        is not None
    )
    added = False

    @callback
    def _async_add() -> None:
        nonlocal added
        if added or not (known or coordinator.sleep.reported):
            return
        added = True
        async_add_entities([MeatPiSleepStateSensorEntity(config_entry)])

    _async_add()
    config_entry.async_on_unload(coordinator.async_add_listener(_async_add))


@callback
def _async_setup_reported_sensors(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the sensors that come with a device's own word in a push.

    The Sleep state sensor (firmware 6.0.0-beta.17, above), and "Battery
    protection last acted" and "Battery low last warned" (firmware
    6.0.0-beta.18) in the same way: each at the device's first push that
    carries its time (0 included: the protection never acted, there is no
    warning on record), and at once for an entry that had the sensor
    before.
    """
    _async_setup_sleep_sensor(hass, config_entry, async_add_entities)
    coordinator = config_entry.runtime_data.coordinator
    async_add_once_reported(
        hass,
        config_entry,
        async_add_entities,
        Platform.SENSOR,
        BATTERY_PROTECT_TIME_KEY,
        lambda: coordinator.sleep.protect_epoch is not None,
        lambda: MeatPiBatteryProtectTimeSensorEntity(config_entry),
    )
    async_add_once_reported(
        hass,
        config_entry,
        async_add_entities,
        Platform.SENSOR,
        BATTERY_LOW_TIME_KEY,
        lambda: coordinator.sleep.low_epoch is not None,
        lambda: MeatPiBatteryLowTimeSensorEntity(config_entry),
    )


@callback
def _async_setup_trouble_codes_sensor(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the Trouble codes sensor to a device whose firmware keeps the report.

    Added when the capability probe finds the route (a device asleep at the
    start, or updated to such a firmware later, gets it then), and at once
    for an entry that had it before, so that its last state stands while
    the device sleeps. A device without the route never gets one.
    """
    known = (
        er.async_get(hass).async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{config_entry.entry_id}_{TROUBLE_CODES_KEY}",
        )
        is not None
    )
    added = False

    @callback
    def _async_add() -> None:
        nonlocal added
        runtime = getattr(config_entry, "runtime_data", None)
        if added or runtime is None or runtime.trouble_codes is None:
            return
        if not (known or runtime.capabilities.trouble_codes):
            return
        added = True
        async_add_entities([MeatPiTroubleCodesSensorEntity(config_entry)])

    _async_add()
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{SIGNAL_CAPABILITIES_UPDATED}_{config_entry.entry_id}",
            _async_add,
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""

    async_add_entities(
        [
            MeatPiSensorEntity(config_entry, description)
            for description in SENSOR_DESCRIPTIONS
        ]
        + [MeatPiLastSeenSensorEntity(config_entry)],
    )

    # Product-specific sensors declared by the device catalog (keys into
    # the pushed "status" object, like the static descriptions above).
    catalog_sensors = config_entry.runtime_data.device_profile.extra_sensors
    if catalog_sensors:
        async_add_entities(
            MeatPiSensorEntity(
                config_entry, _build_catalog_sensor_description(definition),
            )
            for definition in catalog_sensors
        )

    _async_setup_reported_sensors(hass, config_entry, async_add_entities)
    _async_setup_trouble_codes_sensor(hass, config_entry, async_add_entities)

    DYNAMIC_PID_SENSORS[config_entry.entry_id] = {}
    get_pid_config_tables(config_entry.entry_id)

    def _cleanup_dynamic_state() -> None:
        DYNAMIC_PID_SENSORS.pop(config_entry.entry_id, None)
        cleanup_entry_pid_state(config_entry.entry_id)
        _PID_CAP_WARNED.discard(config_entry.entry_id)

    config_entry.async_on_unload(_cleanup_dynamic_state)

    restored_entities = _restore_pid_entities(hass, config_entry)
    if restored_entities:
        async_add_entities(restored_entities)

    async def _async_process_pid_update(data: dict[str, Any]) -> None:
        sensors = DYNAMIC_PID_SENSORS.get(config_entry.entry_id)
        tables = PID_CONFIG_TABLES.get(config_entry.entry_id)
        if not isinstance(data, dict) or sensors is None or tables is None:
            return
        # A v6 device sends its config after a registration and when a
        # table changed, mostly in a push without a single value: it is
        # taken whenever it comes and used when a PID's first value does.
        config_pushed = tables.update(data.get("config"))
        raw_pid_data = data.get("autopid_data")
        pid_data = raw_pid_data if isinstance(raw_pid_data, dict) else {}
        if not pid_data and not (config_pushed and sensors):
            return
        pid_config = tables.sensors()
        new_entities = _discover_new_pid_entities(
            hass, config_entry, sensors, pid_data, pid_config,
        )
        if new_entities:
            async_add_entities(new_entities)
        # Persist on every PID push, not only when a new PID appeared: a
        # corrected unit/class on an already-known PID must survive a
        # restart too. async_update_entry is a no-op when nothing changed.
        persist_pid_entities(hass, config_entry, pid_config)

    @callback
    def handle_pid_update(webhook_id: str, data: dict[str, Any]) -> None:
        # IMPORTANT: multiple WiCAN entries share the same dispatcher signal.
        # Filter by this entry's webhook_id to avoid cross-device entity creation.
        if webhook_id != config_entry.runtime_data.webhook_id:
            return
        hass.async_create_task(_async_process_pid_update(data))

    # Connect the dispatcher signal to handle_pid_update
    unsub = async_dispatcher_connect(hass, DOMAIN, handle_pid_update)
    config_entry.async_on_unload(unsub)


class MeatPiSensorEntity(MeatPiEntity, RestoreSensor):
    """A sensor entity."""

    __slots__ = ("_attr_extra_state_attributes", "_attr_native_value", "_dropped_value_reported")

    entity_description: MeatPiSensorEntityDescription
    _keeps_last_value = True

    def __init__(
        self,
        config_entry: MeatPiConfigEntry,
        entity_description: MeatPiSensorEntityDescription,
    ) -> None:
        super().__init__(config_entry, entity_description)
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        self._dropped_value_reported = False

    def _usable_value(self, key: str, raw_value: Any) -> Any:
        """Normalize a device value into one the state machine will accept.

        When the sensor declares a device class or unit, Home Assistant
        rejects (raises on) non-numeric and non-finite states; drop such
        values to ``None`` instead so one bad reading can never wedge the
        entity or the update pipeline.
        """
        value = self.coordinator.normalize_sensor_value(key, raw_value)
        if value is None or not self._numeric_state_expected:
            return value
        numeric = _coerce_numeric_value(value)
        if numeric is None:
            if not self._dropped_value_reported:
                self._dropped_value_reported = True
                _LOGGER.warning(
                    "Dropping non-numeric value %r for %s (numeric state expected); "
                    "further drops for this sensor will not be logged",
                    raw_value,
                    key,
                )
        else:
            self._dropped_value_reported = False
        return numeric

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        key = self.entity_description.key
        data = self.coordinator.data or {}
        status = data.get("status", {})
        if not isinstance(status, dict) or key not in status:
            # Partial pushes are normal: keep the last value. But the
            # state must still be written, or an availability flip (the
            # staleness health-check failing or recovering, the
            # keep-last-values option changing) would never render and
            # this entity would keep showing its old value as available
            # while every sibling goes unavailable.
            self.async_write_ha_state()
            return

        # Get raw value and normalize it
        self._attr_native_value = self._usable_value(key, status[key])
        self._attr_extra_state_attributes = get_sensor_attributes(
            self.entity_description, self.coordinator.data,
        )

        # Write state to Home Assistant
        self.async_write_ha_state()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (backward compatibility).

        This method is kept for backward compatibility during migration.
        The coordinator pattern now handles updates via _handle_coordinator_update().
        """
        # Coordinator update will trigger _handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Restore entity state."""
        # Restore last known state
        state = await self.async_get_last_sensor_data()
        if state and state.native_value is not None:
            # Normalize restored value using coordinator logic
            self._attr_native_value = self._usable_value(
                self.entity_description.key, state.native_value,
            )

        await super().async_added_to_hass()


class MeatPiLastSeenSensorEntity(MeatPiEntity, RestoreSensor):
    """When the device last pushed data.

    Deliberately stays available while the device is stale: its purpose
    is telling the user how old the readings are (unavailable, or held
    at their last value with the keep-last-values option) while the car
    is parked or the device is asleep. The value survives restarts via
    restore, so "last seen yesterday" is not lost with HA downtime; the
    coordinator reads the same restored state at startup to know whether
    the device has gone quiet (async_restore_last_push).
    """

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiSensorEntityDescription(
                key=LAST_SEEN_KEY,
                translation_key=LAST_SEEN_KEY,
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )
        self._attr_native_value: datetime | None = None

    @property
    def available(self) -> bool:
        """Stay available through staleness — that is the entity's point."""
        return True

    def _handle_coordinator_update(self) -> None:
        """Track the coordinator's push timestamp."""
        last_push = self.coordinator.last_push
        if last_push is not None:
            self._attr_native_value = last_push
        # Written unconditionally so health-check notifications render too.
        self.async_write_ha_state()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (backward compatibility)."""

    async def async_added_to_hass(self) -> None:
        """Restore the last-seen timestamp across restarts."""
        state = await self.async_get_last_sensor_data()
        if state and state.native_value is not None:
            value: Any = state.native_value
            if isinstance(value, str):
                value = dt_util.parse_datetime(value)
            if isinstance(value, datetime):
                self._attr_native_value = value
        await super().async_added_to_hass()


class MeatPiSleepStateSensorEntity(MeatPiEntity, RestoreSensor):
    """What the device does about sleep: awake, counting down, or asleep.

    Read from the device's pushes (firmware 6.0.0-beta.17): ``asleep`` from
    the last push the device sends when it goes to sleep, ``countdown``
    while something will put it to sleep (the attributes say what, and
    when), ``awake`` otherwise. Stays available while the device is away,
    like Connected and Last seen: that it is asleep is what it reports. A
    device that went quiet without saying so is not known to be asleep:
    the state is unknown then. After a restart of Home Assistant the state
    from before stands until the device is heard from.
    """

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiSensorEntityDescription(
                key=SLEEP_STATE_KEY,
                translation_key=SLEEP_STATE_KEY,
                device_class=SensorDeviceClass.ENUM,
                options=list(SLEEP_STATES),
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )
        self._restored: str | None = None

    @property
    def available(self) -> bool:
        """Stay available while the device sleeps: that is what it reports."""
        return True

    @property
    def native_value(self) -> str | None:
        """The state from the device's pushes, or the one from before a restart."""
        sleep = self.coordinator.sleep
        online = self.coordinator.device_online
        if sleep.reported:
            return sleep_state(sleep, online)
        if self._restored == SLEEP_STATE_ASLEEP or online is not False:
            return self._restored
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """What will put the device to sleep, and the times that go with it."""
        sleep = self.coordinator.sleep
        if not sleep.reported:
            return {}
        return {
            "cause": sleep.cause,
            "sleeps_at": sleep.sleeps_at,
            "wakes_at": sleep.wakes_at,
            "kept_awake_until": sleep.kept_awake_until,
        }

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the coordinator)."""

    async def async_added_to_hass(self) -> None:
        """Take the state from before a restart until the device is heard from."""
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value in SLEEP_STATES:
            self._restored = str(last.native_value)
        await super().async_added_to_hass()


class MeatPiBatteryProtectTimeSensorEntity(MeatPiEntity, RestoreSensor):
    """When the device's battery protection last acted.

    Read from the device's pushes (firmware 6.0.0-beta.18). The device
    keeps the time after the battery is back, as the record of it, and a
    sleeping device wakes once to report a new one: the value is the
    device's last word and stays, available, while the device is asleep or
    out of reach. Unknown when the protection never acted, or acted while
    the device's clock was not set. After a restart of Home Assistant the
    time from before stands until the device sends it again.
    """

    __slots__ = ("_restored",)

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiSensorEntityDescription(
                key=BATTERY_PROTECT_TIME_KEY,
                translation_key=BATTERY_PROTECT_TIME_KEY,
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )
        self._restored: datetime | None = None

    @property
    def available(self) -> bool:
        """Stay available while the device sleeps: its last word stands."""
        return True

    @property
    def native_value(self) -> datetime | None:
        """The time the device last reported, or the one from before a restart."""
        sleep = self.coordinator.sleep
        if sleep.protect_epoch is None:
            return self._restored
        return sleep.protect_time

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the coordinator)."""

    async def async_added_to_hass(self) -> None:
        """Take the time from before a restart until the device sends it again."""
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, datetime):
            self._restored = last.native_value
        await super().async_added_to_hass()


class MeatPiBatteryLowTimeSensorEntity(MeatPiEntity, RestoreSensor):
    """When the device last gave its low-battery warning.

    Read from the device's pushes (firmware 6.0.0-beta.18). The warning
    itself (the Battery low sensor) can be over before Home Assistant hears
    of it: the battery falls under the level at night with no WiFi in
    reach, and by the first push after the car is started it is back. The
    device keeps the time and the reading of its last warning for that,
    and a time that is new here says that there was one. The ``voltage``
    attribute is the reading at that warning.

    The device keeps the record while it has power and sends 0 after a
    power cut: that takes nothing away here. The value is the device's
    last word and stays, available, while the device is asleep or out of
    reach, and across a restart of Home Assistant. Unknown as long as no
    warning is on record.
    """

    __slots__ = ("_restored", "_restored_volts")

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiSensorEntityDescription(
                key=BATTERY_LOW_TIME_KEY,
                translation_key=BATTERY_LOW_TIME_KEY,
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )
        self._restored: datetime | None = None
        self._restored_volts: float | None = None

    @property
    def available(self) -> bool:
        """Stay available while the device sleeps: its last word stands."""
        return True

    @property
    def native_value(self) -> datetime | None:
        """The time of the last warning on record, or the one from before a restart."""
        return self.coordinator.sleep.low_time or self._restored

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The reading at that warning (None: not known)."""
        volts = self.coordinator.sleep.low_volts or self._restored_volts
        return {ATTR_VOLTAGE: volts or None}

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the coordinator)."""

    async def async_added_to_hass(self) -> None:
        """Take the record from before a restart: it stands until a newer one."""
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, datetime):
            self._restored = last.native_value
        state = await self.async_get_last_state()
        volts = state.attributes.get(ATTR_VOLTAGE) if state is not None else None
        if isinstance(volts, (int, float)) and not isinstance(volts, bool):
            self._restored_volts = float(volts)
        await super().async_added_to_hass()


def _restored_codes(value: Any) -> list[TroubleCode]:
    """The codes a Trouble codes sensor showed before a restart."""
    if not isinstance(value, list):
        return []
    codes: list[TroubleCode] = []
    for item in value[:DTC_MAX_CODES]:
        code = item.get("code") if isinstance(item, dict) else None
        if not isinstance(code, str) or not 0 < len(code) <= DTC_CODE_MAX_LENGTH:
            continue
        kind, ecu, description = (item.get(key) for key in ("kind", "ecu", "description"))
        codes.append(
            TroubleCode(
                code=code,
                kind=kind if isinstance(kind, str) else None,
                ecu=ecu if isinstance(ecu, str) else None,
                description=description if isinstance(description, str) else None,
            ),
        )
    return codes


class MeatPiTroubleCodesSensorEntity(MeatPiEntity, RestoreSensor):
    """The car's trouble codes, as the device's last scan found them.

    The state is the number of distinct codes (a code that is stored and
    permanent, or that two control units report, counts once). Unknown
    while the device has not finished a scan since it started: that is not
    "no codes". The ``codes`` attribute lists each code with its kind
    (stored, pending, permanent), its control unit and the description the
    code databases on the device have for it, at most DTC_MAX_CODES of
    them; ``mil``, ``last_scan``, ``ecus``, ``scanning`` and ``enabled``
    (trouble codes switched on on the device) go with it.

    The report is read at a push only (dtc.py): a sleeping device is never
    woken for it. A reading of the car: unavailable while the device is
    away, or held with the keep-last-values option. After a restart of
    Home Assistant what it showed before stands until the device is read.
    """

    __slots__ = ("_restored_attributes", "_restored_value")

    _keeps_last_value = True

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(
            config_entry,
            MeatPiSensorEntityDescription(
                key=TROUBLE_CODES_KEY,
                translation_key=TROUBLE_CODES_KEY,
                state_class=SensorStateClass.MEASUREMENT,
            ),
        )
        self._restored_value: int | None = None
        self._restored_attributes: dict[str, Any] = {}

    @property
    def native_value(self) -> int | None:
        """The number of codes, or the one from before a restart."""
        trouble_codes = self.config_entry.runtime_data.trouble_codes
        report = trouble_codes.report if trouble_codes is not None else None
        if report is None:
            return self._restored_value
        return report.count if report.valid else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The codes and what the device says about its scan."""
        trouble_codes = self.config_entry.runtime_data.trouble_codes
        report = trouble_codes.report if trouble_codes is not None else None
        if report is None:
            return self._restored_attributes
        return {
            "codes": [code.as_dict() for code in report.codes[:DTC_MAX_CODES]],
            "mil": report.mil,
            "last_scan": report.scanned_at,
            "ecus": report.ecus,
            "scanning": report.scanning,
            "enabled": report.enabled,
            "last_error": report.error,
        }

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the report)."""

    async def async_added_to_hass(self) -> None:
        """Take what was shown before a restart; follow the report from now on."""
        last = await self.async_get_last_sensor_data()
        value = last.native_value if last is not None else None
        if isinstance(value, (int, float, str, Decimal)):
            try:
                self._restored_value = int(value)
            except ValueError:
                self._restored_value = None
        state = await self.async_get_last_state()
        trouble_codes = self.config_entry.runtime_data.trouble_codes
        if state is not None:
            codes = _restored_codes(state.attributes.get("codes"))
            last_scan = state.attributes.get("last_scan")
            last_error = state.attributes.get("last_error")
            self._restored_attributes = {
                "codes": [code.as_dict() for code in codes],
                "mil": state.attributes.get("mil"),
                "last_scan": dt_util.parse_datetime(last_scan)
                if isinstance(last_scan, str)
                else None,
                "ecus": state.attributes.get("ecus"),
                "scanning": False,
                "enabled": state.attributes.get("enabled"),
                "last_error": last_error if isinstance(last_error, str) else None,
            }
            if trouble_codes is not None and self._restored_value is not None:
                # What the sensor showed is known: a code is new only after it.
                trouble_codes.async_seed_known(codes)
        if trouble_codes is not None:
            self.async_on_remove(
                trouble_codes.async_add_listener(self.async_write_ha_state),
            )
        await super().async_added_to_hass()


class MeatPiPidSensorEntity(MeatPiEntity, RestoreSensor):
    """Dynamic PID sensor entity."""

    __slots__ = (
        "_attr_native_value",
        "_dropped_value_reported",
        "_numeric_seen",
        "_pid_key",
    )

    entity_description: MeatPiSensorEntityDescription
    _keeps_last_value = True

    def __init__(
        self,
        config_entry: MeatPiConfigEntry,
        pid_key: str,
        entity_description: MeatPiSensorEntityDescription,
    ) -> None:
        _LOGGER.debug("Creating MeatPiPidSensorEntity for PID: %s", pid_key)
        super().__init__(config_entry, entity_description)
        self._pid_key = pid_key
        self._attr_unique_id = f"{config_entry.entry_id}_pid_{pid_key}"
        self._attr_native_value = None  # Initialize to None
        self._numeric_seen = False
        self._dropped_value_reported = False

    @property
    def state_class(self) -> SensorStateClass | None:
        """Return the description's state_class once the PID has proven numeric.

        PID values are usually numbers (rpm, temperature) but can be text
        (gear position, VIN). Latching state_class on the first numeric
        value keeps long-term statistics for numeric PIDs while letting text
        PIDs work instead of failing every state write.
        """
        if self._numeric_seen:
            return self.entity_description.state_class
        return None

    def _usable_value(self, raw_value: Any) -> Any:
        """Normalize a PID value into one the state machine will accept."""
        value = self.coordinator.normalize_sensor_value(self._pid_key, raw_value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._numeric_seen = True
            self._dropped_value_reported = False
            return self._rounded(value)
        if value is None or not self._numeric_state_expected:
            return value
        numeric = _coerce_numeric_value(value)
        if numeric is None:
            if not self._dropped_value_reported:
                self._dropped_value_reported = True
                _LOGGER.warning(
                    "Dropping non-numeric value %r for PID %s (numeric state "
                    "expected); further drops for this sensor will not be logged",
                    raw_value,
                    self._pid_key,
                )
        else:
            self._numeric_seen = True
            self._dropped_value_reported = False
            numeric = self._rounded(numeric)
        return numeric

    def _rounded(self, value: float) -> int | float:
        """Keep three decimals of a computed value; a whole number stays one.

        The device computes a PID's value from the reply's bytes
        (``B3*100/255``), so a state read ``25.0980392156863``.
        """
        if isinstance(value, float) and self._pid_key not in _UNROUNDED_PID_KEYS:
            return round(value, PID_VALUE_DECIMALS)
        return value

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        data = self.coordinator.data or {}
        pid_data = data.get("autopid_data", {})
        if isinstance(pid_data, dict) and self._pid_key in pid_data:
            self._attr_native_value = self._usable_value(pid_data[self._pid_key])
        # Always write, even when this PID is absent from the push (the
        # vehicle may have stopped reporting it): availability flips from
        # the staleness health-check or the keep-last-values option must
        # render on restored PID sensors too, not leave them frozen.
        self.async_write_ha_state()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (backward compatibility).

        Coordinator pattern now handles updates via _handle_coordinator_update().
        """

    async def async_added_to_hass(self) -> None:
        """Restore the last known value and seed from current coordinator data."""
        state = await self.async_get_last_sensor_data()
        if state:
            self._attr_native_value = self._usable_value(state.native_value)
        # Newly discovered PID entities are added via dispatcher after
        # coordinator.handle_webhook_data() has already notified existing
        # listeners, so seed from the current payload instead of leaving the
        # entity unknown until the next push.
        data = self.coordinator.data or {}
        pid_data = data.get("autopid_data")
        if isinstance(pid_data, dict) and self._pid_key in pid_data:
            self._attr_native_value = self._usable_value(pid_data[self._pid_key])
        await super().async_added_to_hass()
