"""Switch platform for MeatPi devices: the Keep awake switch.

On, Home Assistant holds a keep-awake lease on the device (firmware
6.0.0-beta.17): the device's sleep delay does not put it to sleep while the
lease runs, a low battery still does. The lease is short and renewed while
the switch is on (sleep.py), so a Home Assistant that goes away cannot keep
a car awake for long.

The car stays polled while the device is kept awake (the device's own pause
under its sleep voltage is lifted for the lease): the switch asks for that.
The action ``wican.keep_awake`` can ask for awake only; the ``polling``
attribute says which it is.

The switch says what Home Assistant wants, not what the device does at this
moment: it stays on while the device is asleep or out of reach, and the
lease is set again when the device pushes next. It is added when the
capability probe finds the sleep requests, like the control buttons.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import KEEP_AWAKE_KEY, SIGNAL_CAPABILITIES_UPDATED
from .entity import MeatPiEntity

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry
    from .sleep import KeepAwake

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0

ATTR_UNTIL = "until"
ATTR_POLLING = "polling"

KEEP_AWAKE_DESCRIPTION = SwitchEntityDescription(
    key=KEEP_AWAKE_KEY,
    translation_key=KEEP_AWAKE_KEY,
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the Keep awake switch once the device is known to take the request."""
    added = False

    @callback
    def _async_add_supported() -> None:
        nonlocal added
        # The platform may outlive the runtime data during unload races.
        runtime = getattr(config_entry, "runtime_data", None)
        if added or runtime is None or runtime.keep_awake is None:
            return
        if not runtime.capabilities.sleep_requests:
            return
        added = True
        async_add_entities([MeatPiKeepAwakeSwitch(config_entry, runtime.keep_awake)])

    _async_add_supported()
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{SIGNAL_CAPABILITIES_UPDATED}_{config_entry.entry_id}",
            _async_add_supported,
        ),
    )


class MeatPiKeepAwakeSwitch(MeatPiEntity, SwitchEntity, RestoreEntity):
    """Keep the device awake for as long as this is on."""

    __slots__ = ("_keep_awake",)

    def __init__(self, config_entry: MeatPiConfigEntry, keep_awake: KeepAwake) -> None:
        """Bind the switch to the entry's keep-awake lease."""
        super().__init__(config_entry, KEEP_AWAKE_DESCRIPTION)
        self._keep_awake = keep_awake

    @property
    def available(self) -> bool:
        """Stay available while the device is away: this is what is wanted."""
        return True

    @property
    def is_on(self) -> bool:
        """Whether Home Assistant wants the device kept awake."""
        return self._keep_awake.wanted

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Until when (a keep-awake with a duration), and whether the car is polled."""
        until = self._keep_awake.until
        return {
            ATTR_UNTIL: until.isoformat() if until is not None else None,
            ATTR_POLLING: self._keep_awake.poll,
        }

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this switch carries no push state)."""

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Keep the device awake until this is switched off."""
        await self._keep_awake.async_start()

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Let the device sleep again by its own rules."""
        await self._keep_awake.async_stop()

    async def async_added_to_hass(self) -> None:
        """Follow the lease, and take up what was wanted before a restart."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._keep_awake.async_add_listener(self.async_write_ha_state),
        )
        if self._keep_awake.wanted:
            return
        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state != STATE_ON:
            return
        until = _parse_until(last_state.attributes.get(ATTR_UNTIL))
        now = dt_util.utcnow()
        if until is not None and until <= now:
            return  # the time it was asked for ran out while Home Assistant was down
        # awake only is kept across the restart; anything else is the default
        poll = last_state.attributes.get(ATTR_POLLING) is not False
        try:
            await self._keep_awake.async_start(
                until - now if until is not None else None, poll=poll,
            )
        except HomeAssistantError as err:
            # the device asks for its password, or its firmware changed
            _LOGGER.debug(
                "%s: keep awake not taken up again (%s)", self.config_entry.title, err,
            )


def _parse_until(value: Any) -> datetime | None:
    """The stored `until` attribute as an aware time, or None."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    return dt_util.as_utc(parsed) if parsed is not None else None
