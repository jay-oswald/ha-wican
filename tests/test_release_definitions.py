"""The release-definitions option: only the definitions this release bundles.

By default the PID definitions (params.json) and the device catalog are
fetched from GitHub at each setup and used over the bundled copies, so a
parameter merged upstream changes a sensor with no integration update. A
unit given that way to a sensor that had none suppresses its long-term
statistics. With the option on, nothing is fetched, nothing stored is
applied, and the sensors keep the release's definitions.

Everything runs through the device simulator: real webhook, coordinator
and entities.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.wican import param_loader
from custom_components.wican.catalog import _CatalogManager
from custom_components.wican.const import (
    CONF_POST_INTERVAL,
    CONF_RELEASE_DEFINITIONS,
    DOMAIN,
)
from custom_components.wican.devices import (
    DEVICE_TYPE_ESPNETLINK,
    get_profile,
    is_known_device_type,
)
from custom_components.wican.param_loader import ParamsFetchResult

from .conftest import MockConfigEntry

if TYPE_CHECKING:
    from collections.abc import Generator

    from homeassistant.core import HomeAssistant

    from tests.device_sim import MeatPiDeviceSimulator

# A parameter no bundled params.json defines, which GitHub's copy does.
PID = "HouseOnlyPid"
SENSOR = "sensor.wican_sim_houseonlypid"
FETCHED_PARAM = {
    "HOUSEONLYPID": {
        "description": "Defined only upstream",
        "settings": {"unit": "°", "class": "none"},
    },
}
RELEASE = {CONF_POST_INTERVAL: 15, CONF_RELEASE_DEFINITIONS: True}
LATEST = {CONF_POST_INTERVAL: 15, CONF_RELEASE_DEFINITIONS: False}
REFRESH_DEFS = "button.wican_sim_refresh_integration_definitions"

SOLARPI_CATALOG = {
    "schema": 1,
    "device_types": {
        "solarpi": {
            "model": "SolarPi",
            "hw_keywords": ["solarpi"],
            "supports_obd_pids": False,
            "supports_gps": False,
            "firmware": {
                "repo": "meatpiHQ/solarpi-fw",
                "asset_pattern": "solarpi-fw_*.bin",
            },
        },
    },
}


@pytest.fixture(autouse=True)
def bundled_params() -> Generator[dict[str, Any]]:
    """Keep the module-global params table pristine across tests."""
    saved = dict(param_loader._PARAMS)
    yield saved
    param_loader._PARAMS.clear()
    param_loader._PARAMS.update(saved)


@pytest.fixture
def github() -> Generator[AsyncMock]:
    """GitHub's params.json: the bundled one with one parameter added."""
    fetch = AsyncMock(
        side_effect=lambda *_args, **_kwargs: ParamsFetchResult(
            ok=True, data={**param_loader._load_params(), **FETCHED_PARAM}, etag="e1",
        ),
    )
    with patch.object(param_loader, "async_fetch_params_from_github", fetch):
        yield fetch


def _unit(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.attributes.get("unit_of_measurement")


async def _push(device: MeatPiDeviceSimulator) -> None:
    await device.push_and_settle(device.pids({PID: -6}))


async def _set_options(device: MeatPiDeviceSimulator, **options: Any) -> None:
    assert device.entry is not None
    device.hass.config_entries.async_update_entry(
        device.entry, options={**device.entry.options, **options},
    )
    await device.hass.async_block_till_done()


async def test_by_default_github_gives_the_sensor_its_unit(
    device: MeatPiDeviceSimulator, hass: HomeAssistant, github: AsyncMock,
) -> None:
    """The behaviour the option exists to turn off."""
    await device.async_setup(options=LATEST)
    await _push(device)

    assert github.await_count == 1
    assert _unit(hass, SENSOR) == "°"


async def test_release_definitions_fetch_nothing_and_keep_the_unit(
    device: MeatPiDeviceSimulator, hass: HomeAssistant, github: AsyncMock,
) -> None:
    """No fetch, and a copy fetched before is not applied either."""
    manager = param_loader._get_manager(hass)
    await manager._store.async_save(
        {"params": {**param_loader._PARAMS, **FETCHED_PARAM}, "etag": "e0", "fetched_at": 0},
    )

    await device.async_setup(options=RELEASE)
    await _push(device)

    github.assert_not_awaited()
    assert "HOUSEONLYPID" not in param_loader._PARAMS
    assert _unit(hass, SENSOR) is None


async def test_turning_the_option_on_and_off_sets_the_sensors_up_again(
    device: MeatPiDeviceSimulator,
    hass: HomeAssistant,
    github: AsyncMock,
    bundled_params: dict[str, Any],
) -> None:
    """A changed option reloads the entry onto the definitions it asks for."""
    await device.async_setup(options=LATEST)
    await _push(device)
    assert _unit(hass, SENSOR) == "°"

    await _set_options(device, **{CONF_RELEASE_DEFINITIONS: True})
    await _push(device)
    assert bundled_params == param_loader._PARAMS
    assert _unit(hass, SENSOR) is None
    assert github.await_count == 1

    await _set_options(device, **{CONF_RELEASE_DEFINITIONS: False})
    await _push(device)
    assert github.await_count == 2
    assert _unit(hass, SENSOR) == "°"


async def test_another_option_changed_reloads_nothing(
    device: MeatPiDeviceSimulator, hass: HomeAssistant, github: AsyncMock,
) -> None:
    """Only the definitions option sets the entry up again."""
    await device.async_setup(options=RELEASE)
    assert device.entry is not None
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _set_options(device, keep_last_values=True)
    reload.assert_not_called()


async def test_refresh_button_refuses_with_release_definitions(
    device: MeatPiDeviceSimulator, hass: HomeAssistant, github: AsyncMock,
) -> None:
    """The button says why it does nothing, and fetches nothing."""
    await device.async_setup(options=RELEASE)

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "button", "press", {"entity_id": REFRESH_DEFS}, blocking=True,
        )
    assert raised.value.translation_key == "definitions_follow_release"
    github.assert_not_awaited()


async def test_catalog_is_the_bundled_one_with_release_definitions(
    hass: HomeAssistant, mock_catalog_fetch: AsyncMock,
) -> None:
    """A stored catalog is not applied and none is fetched."""
    MockConfigEntry(domain=DOMAIN, options=RELEASE).add_to_hass(hass)
    manager = _CatalogManager(hass)
    await manager._store.async_save({"catalog": SOLARPI_CATALOG, "fetched_at": 0})

    await manager.async_ensure_loaded()
    await hass.async_block_till_done()

    assert not is_known_device_type("solarpi")
    assert get_profile(DEVICE_TYPE_ESPNETLINK).extra_sensors
    mock_catalog_fetch.assert_not_called()
    assert await manager.async_refresh() is False
    mock_catalog_fetch.assert_not_called()


async def test_catalog_follows_the_option_both_ways(
    hass: HomeAssistant, mock_catalog_fetch: AsyncMock,
) -> None:
    """Stored catalog in use, then the bundled one, then the stored again."""
    entry = MockConfigEntry(domain=DOMAIN, options=LATEST)
    entry.add_to_hass(hass)
    manager = _CatalogManager(hass)
    await manager._store.async_save({"catalog": SOLARPI_CATALOG, "fetched_at": 0})

    await manager.async_ensure_loaded()
    await hass.async_block_till_done()
    assert is_known_device_type("solarpi")

    hass.config_entries.async_update_entry(entry, options=RELEASE)
    await manager.async_ensure_loaded()
    assert not is_known_device_type("solarpi")

    hass.config_entries.async_update_entry(entry, options=LATEST)
    await manager.async_ensure_loaded()
    await hass.async_block_till_done()
    assert is_known_device_type("solarpi")


async def test_catalog_fetched_after_the_option_came_on_is_not_applied(
    hass: HomeAssistant,
) -> None:
    """A fetch in flight as the option comes on changes nothing."""
    entry = MockConfigEntry(domain=DOMAIN, options=LATEST)
    entry.add_to_hass(hass)
    manager = _CatalogManager(hass)

    async def fetched_late(_hass: HomeAssistant) -> dict[str, Any]:
        hass.config_entries.async_update_entry(entry, options=RELEASE)
        return SOLARPI_CATALOG

    with patch("custom_components.wican.catalog._async_fetch_remote", fetched_late):
        assert await manager.async_refresh() is False
    assert not is_known_device_type("solarpi")


async def test_options_flow_offers_the_option_off_by_default(
    hass: HomeAssistant,
) -> None:
    """Off unless chosen, and shown as chosen afterwards."""
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_POST_INTERVAL: 15})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_RELEASE_DEFINITIONS in str(result["data_schema"])
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_POST_INTERVAL: 15},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RELEASE_DEFINITIONS] is False

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_POST_INTERVAL: 15, CONF_RELEASE_DEFINITIONS: True},
    )
    assert entry.options[CONF_RELEASE_DEFINITIONS] is True

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_POST_INTERVAL: 15},
    )
    assert result["data"][CONF_RELEASE_DEFINITIONS] is True
