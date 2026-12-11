"""Whether the definitions come only from this release (see CONF_RELEASE_DEFINITIONS)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import CONF_RELEASE_DEFINITIONS, DEFAULT_RELEASE_DEFINITIONS, DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def release_definitions(hass: HomeAssistant) -> bool:
    """True when any WiCAN entry asks for the definitions this release bundles.

    The PID parameters and the device catalog are one copy for every entry,
    so an entry that asks for the release's keeps them all on it. Read from
    the entries' options each time, so a changed option holds at the next
    setup with nothing kept elsewhere.
    """
    return any(
        entry.options.get(CONF_RELEASE_DEFINITIONS, DEFAULT_RELEASE_DEFINITIONS)
        for entry in hass.config_entries.async_entries(DOMAIN)
    )
