"""Button platform for MeatPi devices.

Control buttons exist only on devices whose capability probe found the V6
HTTP API; a description can additionally require a specific firmware
component. Buttons are added dynamically when the probe completes, so a
device that is offline at startup — or gets OTA-updated to V6 later — grows
its buttons without a reload (same pattern as the dynamic PID sensors).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .catalog import async_refresh_device_catalog
from .const import (
    DOMAIN,
    SCAN_TROUBLE_CODES_KEY,
    SIGNAL_CAPABILITIES_UPDATED,
    SLEEP_NOW_KEY,
)
from .definitions import release_definitions
from .entity import MeatPiEntity
from .exceptions import MeatPiApiConnectionError, MeatPiApiError
from .helpers import api_command_error
from .param_loader import async_force_params_refresh
from .sleep import async_request_sleep

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry
    from .api import DeviceCapabilities, MeatPiApiClient

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class MeatPiButtonEntityDescription(ButtonEntityDescription):
    """Describes a MeatPi control button and its capability requirements."""

    press_fn: Callable[[MeatPiApiClient], Coroutine[Any, Any, None]]
    required_component: str | None = None
    """Firmware component that must be present; None means any device with
    the control HTTP API supports this button."""


BUTTON_DESCRIPTIONS: tuple[MeatPiButtonEntityDescription, ...] = (
    MeatPiButtonEntityDescription(
        key="restart",
        translation_key="restart",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        press_fn=lambda api: api.async_restart(),
    ),
    MeatPiButtonEntityDescription(
        key="sync_time",
        translation_key="sync_time",
        entity_category=EntityCategory.CONFIG,
        required_component="rtc_manager",
        press_fn=lambda api: api.async_sync_time(),
    ),
)


REFRESH_DEFINITIONS_DESCRIPTION = ButtonEntityDescription(
    key="refresh_definitions",
    translation_key="refresh_definitions",
    entity_category=EntityCategory.CONFIG,
)

# Store and forward (2026-11-06): pull the device's log now instead of
# waiting for the next reconnect. Needs the data_logger component.
CATCH_UP_HISTORY_DESCRIPTION = ButtonEntityDescription(
    key="catch_up_history",
    translation_key="catch_up_history",
    entity_category=EntityCategory.CONFIG,
)
CATCH_UP_HISTORY_COMPONENT = "data_logger"

# Sleep requests (firmware 6.0.0-beta.17): put the device to sleep now. It
# wakes by its battery voltage; a wake time goes with the `sleep` action.
SLEEP_NOW_DESCRIPTION = ButtonEntityDescription(
    key=SLEEP_NOW_KEY,
    translation_key=SLEEP_NOW_KEY,
    entity_category=EntityCategory.CONFIG,
)

# Trouble codes (firmware 6): ask the device to scan the car now. The scan
# only reads; clearing codes is not offered.
SCAN_TROUBLE_CODES_DESCRIPTION = ButtonEntityDescription(
    key=SCAN_TROUBLE_CODES_KEY,
    translation_key=SCAN_TROUBLE_CODES_KEY,
)


def _own_class_buttons(
    config_entry: MeatPiConfigEntry,
    capabilities: DeviceCapabilities,
    added_keys: set[str],
) -> list[ButtonEntity]:
    """The buttons with a class of their own this device can have and has not.

    Each sits behind what it needs: the data logger for the catch-up, the
    sleep requests (firmware 6.0.0-beta.17) for Sleep now, the trouble code
    report for Scan trouble codes.
    """
    buttons: list[ButtonEntity] = []
    if (
        CATCH_UP_HISTORY_DESCRIPTION.key not in added_keys
        and capabilities.has_component(CATCH_UP_HISTORY_COMPONENT)
    ):
        buttons.append(
            MeatPiCatchUpHistoryButton(config_entry, CATCH_UP_HISTORY_DESCRIPTION),
        )
    if SLEEP_NOW_DESCRIPTION.key not in added_keys and capabilities.sleep_requests:
        buttons.append(MeatPiSleepNowButton(config_entry, SLEEP_NOW_DESCRIPTION))
    if (
        SCAN_TROUBLE_CODES_DESCRIPTION.key not in added_keys
        and capabilities.trouble_codes
    ):
        buttons.append(
            MeatPiScanTroubleCodesButton(config_entry, SCAN_TROUBLE_CODES_DESCRIPTION),
        )
    return buttons


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MeatPi control buttons for capabilities as they are discovered."""
    # The refresh-definitions button exists on every device (it talks
    # to GitHub, not to the device, so no capability gating applies).
    # Guarded like everything else against unload races.
    if getattr(config_entry, "runtime_data", None) is not None:
        async_add_entities(
            [
                MeatPiRefreshDefinitionsButton(
                    config_entry, REFRESH_DEFINITIONS_DESCRIPTION,
                ),
            ],
        )

    added_keys: set[str] = set()

    @callback
    def _async_add_supported_buttons() -> None:
        # The platform may outlive the runtime data during unload races.
        runtime = getattr(config_entry, "runtime_data", None)
        if runtime is None:
            return
        capabilities = runtime.capabilities
        if not capabilities.has_http_api:
            return
        new_entities: list[ButtonEntity] = []
        for description in BUTTON_DESCRIPTIONS:
            if description.key in added_keys:
                continue
            if description.required_component and not capabilities.has_component(
                description.required_component,
            ):
                continue
            new_entities.append(MeatPiButtonEntity(config_entry, description))
            added_keys.add(description.key)
        for button in _own_class_buttons(config_entry, capabilities, added_keys):
            new_entities.append(button)
            added_keys.add(button.entity_description.key)
        if new_entities:
            _LOGGER.debug(
                "Adding %d control button(s) for %s",
                len(new_entities),
                config_entry.title,
            )
            async_add_entities(new_entities)

    # Capabilities may already be known (probe finished before the platform
    # loaded, e.g. after a reload) — add immediately, then follow updates.
    _async_add_supported_buttons()
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{SIGNAL_CAPABILITIES_UPDATED}_{config_entry.entry_id}",
            _async_add_supported_buttons,
        ),
    )


class MeatPiRefreshDefinitionsButton(MeatPiEntity, ButtonEntity):
    """Refresh PID parameter definitions and the device catalog from GitHub.

    The one-click support flow: "your parameter was merged — press
    Refresh integration definitions". Fetches the latest params.json
    (bypassing the setup dedupe window) and the device catalog, then
    reloads the config entry so refreshed definitions apply to existing
    entities. Named to make clear it refreshes downloaded definition
    data — it does not synchronize or touch the device itself.
    """

    __slots__ = ()

    @property
    def available(self) -> bool:
        """The refresh talks to GitHub, not the device: always available."""
        return True

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this button carries no push state)."""

    async def async_press(self) -> None:
        """Fetch fresh definitions and reload the entry to apply them."""
        if release_definitions(self.hass):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="definitions_follow_release",
            )
        params_result = await async_force_params_refresh(self.hass)
        catalog_updated = await async_refresh_device_catalog(self.hass)
        if params_result is None and not catalog_updated:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="definitions_refresh_failed",
            )
        _LOGGER.info(
            "Definitions refresh: parameters %s, catalog %s; reloading %s",
            {True: "updated", False: "up to date", None: "fetch failed"}[
                params_result
            ],
            "updated" if catalog_updated else "unchanged",
            self.config_entry.title,
        )
        # Reload out-of-band: awaiting our own entry's reload from inside
        # one of its entities would deadlock on the unload.
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self.config_entry.entry_id),
        )


class MeatPiCatchUpHistoryButton(MeatPiEntity, ButtonEntity):
    """Pull the device's SD-card log into long-term statistics now.

    The catch-up normally runs by itself when the device reconnects after
    being away (store and forward); this button runs it on request, the
    rate limit aside, for a user who just turned the feature on or wants
    the last drive in without waiting. The run itself is the same
    coalesced, bounded sync; its outcome shows in the diagnostics.
    """

    __slots__ = ()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this button carries no push state)."""

    async def async_press(self) -> None:
        """Start a catch-up run for this entry."""
        from . import async_request_history_sync_now  # noqa: PLC0415, avoids an import cycle at module load

        if not async_request_history_sync_now(self.hass, self.config_entry):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_not_available",
            )


class MeatPiSleepNowButton(MeatPiEntity, ButtonEntity):
    """Put the device to sleep now.

    The device goes to sleep a few seconds after the press, whatever its
    own sleep setting says, and wakes when its battery voltage rises above
    the wake voltage (the engine starts). With the engine running or a
    charger connected that voltage is there already and nothing would wake
    the device: it refuses then, and the message says to use the `sleep`
    action with a wake time. A keep-awake that Home Assistant holds is
    given up with the press.
    """

    __slots__ = ()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this button carries no push state)."""

    async def async_press(self) -> None:
        """Ask the device to go to sleep."""
        await async_request_sleep(self.hass, self.config_entry)


class MeatPiScanTroubleCodesButton(MeatPiEntity, ButtonEntity):
    """Ask the device to scan the car's trouble codes now.

    The device scans by itself every so often (its own setting); this
    button does not wait for that. The scan only reads; its result comes
    to the Trouble codes sensor, which is read again while the scan runs.
    The device refuses while trouble codes are switched off on it, or
    while another job runs on the car's bus: the message says which.
    """

    __slots__ = ()

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (this button carries no push state)."""

    async def async_press(self) -> None:
        """Ask the device to scan."""
        trouble_codes = self.config_entry.runtime_data.trouble_codes
        if trouble_codes is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_not_available",
            )
        await trouble_codes.async_scan()


class MeatPiButtonEntity(MeatPiEntity, ButtonEntity):
    """A control button backed by the device HTTP API."""

    __slots__ = ()

    entity_description: MeatPiButtonEntityDescription

    @callback
    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle webhook event (buttons carry no push state)."""

    async def async_press(self) -> None:
        """Send the button's command to the device."""
        api = self.config_entry.runtime_data.api
        if api is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_not_available",
            )
        try:
            await self.entity_description.press_fn(api)
        except MeatPiApiConnectionError as err:
            # The bound endpoint is unreachable (e.g. the car left home).
            # Re-probe so the endpoint can rebind — typically to the
            # device's VPN tunnel address — for the next press.
            from . import _async_request_capability_probe  # noqa: PLC0415 — avoid import cycle at module load

            self.hass.async_create_task(
                _async_request_capability_probe(self.hass, self.config_entry),
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except MeatPiApiError as err:
            # A 401 among them: the device asks for its admin password,
            # or its app token is no longer valid (the user is asked).
            raise api_command_error(self.hass, self.config_entry, err) from err
