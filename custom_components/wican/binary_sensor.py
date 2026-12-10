"""Binary sensor platform for WiCAN integration."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import (
    ATTR_VOLTAGE,
    STATE_OFF,
    STATE_ON,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.restore_state import RestoreEntity

from .attributes import BINARY_SENSOR_DESCRIPTIONS, MeatPiBinarySensorEntityDescription, get_sensor_attributes
from .const import BATTERY_LOW_KEY, BATTERY_PROTECT_KEY
from .entity import MeatPiEntity, async_add_once_reported

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry
    from .sleep import DeviceSleep

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0

TRUE_STRINGS = {"enable", "true", "online"}


@dataclass(frozen=True, kw_only=True)
class MeatPiBatteryAlertEntityDescription(MeatPiBinarySensorEntityDescription):
    """A battery alert of the device, and where its last word about it is kept."""

    last_word: Callable[[DeviceSleep], bool | None]


# The battery alerts (firmware 6.0.0-beta.18), read from the device's pushes.
BATTERY_LOW_DESCRIPTION = MeatPiBatteryAlertEntityDescription(
    key=BATTERY_LOW_KEY,
    translation_key=BATTERY_LOW_KEY,
    device_class=BinarySensorDeviceClass.BATTERY,
    last_word=lambda sleep: sleep.battery_low,
)
BATTERY_PROTECT_DESCRIPTION = MeatPiBatteryAlertEntityDescription(
    key=BATTERY_PROTECT_KEY,
    translation_key=BATTERY_PROTECT_KEY,
    device_class=BinarySensorDeviceClass.PROBLEM,
    last_word=lambda sleep: sleep.battery_protect,
)

def is_true_status(value: Any) -> bool:
    """Interpret the device's truthy strings/scalars as a boolean."""
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)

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

    # The battery alerts (firmware 6.0.0-beta.18): each one comes with the
    # device's first push that carries its key, like the Sleep state sensor.
    coordinator = config_entry.runtime_data.coordinator
    async_add_once_reported(
        hass,
        config_entry,
        async_add_entities,
        Platform.BINARY_SENSOR,
        BATTERY_LOW_KEY,
        lambda: coordinator.sleep.battery_low is not None,
        lambda: MeatPiBatteryAlertBinarySensorEntity(
            config_entry, BATTERY_LOW_DESCRIPTION,
        ),
    )
    async_add_once_reported(
        hass,
        config_entry,
        async_add_entities,
        Platform.BINARY_SENSOR,
        BATTERY_PROTECT_KEY,
        lambda: coordinator.sleep.battery_protect is not None,
        lambda: MeatPiBatteryProtectBinarySensorEntity(config_entry),
    )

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
        # Restore last known state so logbook has a baseline before first push.
        # Only on/off are known states: comparing against "on" would turn a
        # restored "unavailable" or "unknown" into a fabricated "off", which
        # happens on every restart while the device is offline.
        last_state = await self.async_get_last_state()
        if (
            last_state is not None
            and self._attr_is_on is None
            and last_state.state in (STATE_ON, STATE_OFF)
        ):
            self._attr_is_on = last_state.state == STATE_ON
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


class MeatPiBatteryAlertBinarySensorEntity(
    MeatPiEntity, BinarySensorEntity, RestoreEntity,
):
    """A battery alert of the device, as the device last reported it.

    Read from the device's pushes (firmware 6.0.0-beta.18). A sleeping
    device wakes once to send the push that says an alert changed and
    sleeps again, so the value is the device's last word: it stays, and
    stays available, while the device is asleep or out of reach, like
    Sleep state. Unknown until the device has sent the key. After a
    restart of Home Assistant the state from before stands until it does.
    """

    __slots__ = ("_restored",)

    entity_description: MeatPiBatteryAlertEntityDescription

    def __init__(
        self,
        config_entry: MeatPiConfigEntry,
        entity_description: MeatPiBatteryAlertEntityDescription,
    ) -> None:
        super().__init__(config_entry, entity_description)
        self._restored: bool | None = None

    @property
    def available(self) -> bool:
        """Stay available while the device sleeps: its last word stands."""
        return True

    @property
    def is_on(self) -> bool | None:
        """The device's last word, or the state from before a restart."""
        said = self.entity_description.last_word(self.coordinator.sleep)
        return said if said is not None else self._restored

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this sensor follows the coordinator)."""

    @callback
    def _async_take_stored(self, last: State) -> None:
        """Take what Home Assistant kept of this sensor across its restart."""
        if last.state in (STATE_ON, STATE_OFF):
            self._restored = last.state == STATE_ON

    async def async_added_to_hass(self) -> None:
        """Take the state from before a restart until the device says it again."""
        last = await self.async_get_last_state()
        if last is not None:
            self._async_take_stored(last)
        await super().async_added_to_hass()


class MeatPiBatteryProtectBinarySensorEntity(MeatPiBatteryAlertBinarySensorEntity):
    """The device's battery protection acted and the battery has not recovered.

    The ``voltage`` attribute is the reading of the last time it acted. The
    device keeps it after the battery is back, as the record of it.
    """

    __slots__ = ("_restored_volts",)

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        super().__init__(config_entry, BATTERY_PROTECT_DESCRIPTION)
        self._restored_volts: float | None = None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The reading of the last time the protection acted (None: never)."""
        volts = self.coordinator.sleep.protect_volts
        if volts is None:
            volts = self._restored_volts
        return {ATTR_VOLTAGE: volts or None}

    @callback
    def _async_take_stored(self, last: State) -> None:
        """Take the reading with the state."""
        super()._async_take_stored(last)
        volts = last.attributes.get(ATTR_VOLTAGE)
        if isinstance(volts, (int, float)) and not isinstance(volts, bool):
            self._restored_volts = float(volts)
