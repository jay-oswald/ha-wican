# MeatPi Integration Tests

Comprehensive test suite for the MeatPi (WiCAN) Home Assistant integration.

Key building blocks:

- `device_sim.py`: the multi-device-type simulator. `DEVICE_PRESETS`
  (legacy WiCAN, V6 WiCAN Pro/USB, ESPNetlink, generic MeatPi) plus
  `SimulatedDeviceApi`, the device-side HTTP surface with programmable
  failure modes (offline/timeout/403/500/garbage) and data-logger routes,
  and `SimulatedWebhookFirmware`, the webhook settings a device holds: a
  firmware that reads push replies or one that does not, a reply the
  device does not trust, a webhook pinned on the device.
- `test_device_type_matrix.py` — per-device-type end-to-end scenarios
  (telemetry, control buttons, OTA lifecycle, failure injection).
- `test_history*.py` — the SD-card history backfill: unit, end-to-end,
  hardening, and real in-memory-recorder round-trips.
- `test_history_log.py`: the record of the catch-up (`history_log.py`).
  The word a run ends with, the three places of a pull (asked, where the
  device ended, the next start), the last 40 runs and the counted triggers
  kept across a restart and deleted with the entry, no file for an entry
  whose catch-up never ran, the diagnostics; and the device that says
  "nothing more" before the file it is writing (firmware up to
  6.0.0-beta.18 with more than 64 log files on its card): judged on the
  device's own words, warned once, taken back when a pull reads to the end
  again. The simulator reports the file it writes and its file count
  (`SimulatedDeviceApi.active_log_file`, `logger_extra`).
- `test_keep_last_values.py` — what entities show while the device is away:
  the keep-last-values option, the Connected sensor, and a device that went
  quiet across a Home Assistant restart.
- `test_release_definitions.py`: the option to use only this release's
  definitions: nothing fetched or applied from storage, the sensors set up
  again as it changes, the catalog the bundled one, and the refresh
  button refusing.
- `test_unreachable_device.py`: a device that pushes but that Home
  Assistant cannot reach (asleep at start, on LTE). The repair issue closes
  with a push and the settings still arrive.
- `test_sleeping_device.py`: a car whose adapter sleeps while it is parked.
  A registration that cannot reach a device holding the settings it would
  be given is logged at info level, without the repair issue; so is the
  device of an entry an earlier release made (schema 1.3 and its
  migration). Going quiet and pushing again are logged once each at info
  level. A device that answers the registration with an HTTP error is an
  error whatever it holds, with a repair issue that names the answer.
- `test_sleep_requests.py`: the sleep requests of firmware 6.0.0-beta.17.
  What the pushes say about sleep kept across pushes, the Sleep state
  sensor (a device that says it goes to sleep is away at once, at info
  level), the Keep awake switch and the `keep_awake` action (a short lease,
  renewed, kept as an intent while the device is away), the Sleep now
  button and the `sleep` action with the device's refusals, and none of it
  on a firmware without the requests. The simulator serves the three
  routes (`SimulatedDeviceApi.sleep_requests`).
- `test_battery_alerts.py`: the battery alerts and the short wake of
  firmware 6.0.0-beta.18. The seven status keys kept across pushes (only
  what a push carries, nothing a glitching device claims, a time of 0 is
  "never"), the record of the last low-battery warning (a warning that was
  over before a push got through shows as a new time, and the 0 a device
  sends after a power cut takes no known time away), a short wake that the
  Sleep state sensor does not show as awake (`short_wake` is in every
  push, and a push without it is no short wake), no history catch-up and
  no capability probe retry at a push of a short wake (both wait for the
  next normal wake), and the entities Battery low, Battery low last
  warned, Battery protection and Battery protection last acted: there with
  the keys, on the device's last word while it is asleep or out of reach
  and across a restart of Home Assistant. The simulator sends such a push
  whole (`MeatPiDeviceSimulator.alert_status`) or in `changed` mode
  (`alert_change`).
- `test_trouble_codes.py`: the car's trouble codes (firmware 6,
  `/api/autopid/dtc`). The device's answer read defensively (fields
  missing, `valid: false` is not "no codes", descriptions from the code
  databases on the device), the probe asking only a device with the autopid
  component, the Trouble codes sensor (count, the codes capped at 50,
  unavailable while the device is away, kept across a reload), the report
  read at a push only (never a sleeping device, not more than every five
  minutes, soon after a silence, followed while a scan runs, a device that
  does not answer not asked at every push), the Scan trouble codes button
  and the device's refusals (403, 409), the `wican_dtc` event once per new
  code, none for the codes there were, and clearing never asked for. The
  simulator serves the routes (`SimulatedDeviceApi.dtc_supported`,
  `dtc_answer`, `dtc_scans`, `dtc_scan_refusal`, `dtc_fault`).
- `test_push_reply.py`: settings in the push reply. The revision, when a
  body is sent, the five-minute repeat, a pinned device, the revision in a
  registration, quiet registrations after a push, diagnostics.
- `test_device_auth.py`: a device with its admin password on (firmware
  6.0.0-beta.16, GitHub issue #1106). The simulator's password mode
  (`SimulatedDeviceApi.password`, its app tokens and `auth_seen`, the
  Authorization header of every request): a 401 is not legacy firmware, the
  reauthentication flow, the password exchanged for an app token and never
  stored, the token on every request to the device and on none to GitHub, a
  refused token, the removal.
- `test_device_tls.py`: a device with its encrypted connection (firmware
  6.0.0-beta.18). The simulator's port 443 (`SimulatedDeviceApi.enable_https`,
  `certificate`, `https_running`, `plain_http`, `factory_reset`; a request to
  the https address is judged by its `ssl` argument as a real connection is,
  `tls_seen`, `tls_refused` and `redirected` keep what was served, turned away
  and sent on): the certificate kept at the first contact, every request over
  https to that certificate only, no secret in clear from then on, a redirect
  that is learned and never followed, another certificate and "https switched
  off" asking the user (the `certificate` steps) instead of reading as legacy
  firmware or as an unreachable device, the config flow keeping the
  certificate before the password step. A simulated device without a
  certificate is a firmware before that: its port 443 refuses the connection.
- `test_device_simulation.py` / `test_device_chaos.py` /
  `test_hardening.py` — the hardened-telemetry and failure-injection
  suites.

Adding a new device type? Follow `notes/device-contract/ADDING_A_DEVICE.md` (Part B.5
lists the required test coverage).

## Prerequisites

```bash
pip install -r requirements_test.txt
```

The list includes `home-assistant-frontend`: the tests of the GPS track card
(`test_frontend_card.py`) set the frontend up, and three of them are skipped
where the package is missing.

## Running Tests

### Run all tests
```bash
pytest
```

### Run with coverage report
```bash
pytest --cov=custom_components.wican --cov-report=html
```

This generates an HTML coverage report in `htmlcov/index.html`.

### Run specific test file
```bash
pytest tests/test_coordinator.py
pytest tests/test_config_flow.py
```

### Run specific test function
```bash
pytest tests/test_init.py::test_webhook_post
pytest tests/test_coordinator.py::test_coordinator_normalize_sensor_value_voltage
```

### Run tests matching a pattern
```bash
pytest -k "webhook"
pytest -k "sensor"
```

### Verbose output
```bash
pytest -v
pytest -vv  # Extra verbose
```

### Show test output (print statements)
```bash
pytest -s
```

## Test Structure

```
tests/
├── __init__.py                 # Test package
├── conftest.py                 # Shared fixtures
├── test_init.py                # Integration setup/unload tests
├── test_config_flow.py         # Config flow tests (user + zeroconf)
├── test_coordinator.py         # Coordinator tests
├── test_sensor.py              # Sensor platform tests
├── test_binary_sensor.py       # Binary sensor platform tests
└── test_diagnostics.py         # Diagnostics tests
```

## Test Coverage

| Component | Tests | Description |
|-----------|-------|-------------|
| **Integration** | 6 tests | Setup, unload, webhook handling |
| **Config Flow** | 8 tests | User flow, zeroconf discovery |
| **Coordinator** | 12 tests | Data management, validation, normalization |
| **Sensors** | 7 tests | Static sensors, PID sensors, restoration |
| **Binary Sensors** | 5 tests | Status sensors, on/off states |
| **Diagnostics** | 5 tests | Data collection, redaction |

## Key Test Fixtures

### `mock_config_entry`
Returns a pre-configured MockConfigEntry for testing.

### `mock_webhook_data`
Returns sample webhook data with status and PID information.

### `init_integration`
Sets up a complete integration instance for testing.

### `mock_aiohttp_session`
Mocks HTTP requests to the WiCAN device.

## Example Usage

```python
async def test_my_feature(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_webhook_data: dict,
    hass_client,
) -> None:
    """Test my new feature."""
    entry = init_integration
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    
    client = await hass_client()
    
    # Post webhook data
    await client.post(f"/api/webhook/{webhook_id}", json=mock_webhook_data)
    await hass.async_block_till_done()
    
    # Verify behavior
    state = hass.states.get("sensor.wican_device_wifi_mode")
    assert state.state == "Station"
```

## Continuous Integration

Tests can be integrated into CI/CD pipelines:

```yaml
# .github/workflows/test.yml
name: Tests

on: [push, pull_request]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - uses: actions/setup-python@v4
        with:
          python-version: '3.12'
      - run: pip install -r requirements_test.txt
      - run: pytest --cov --cov-report=xml
      - uses: codecov/codecov-action@v3
```

## Test Categories

Tests are organized by component:
- **Unit tests**: Test individual functions and methods
- **Integration tests**: Test component interactions
- **Platform tests**: Test entity platforms (sensor, binary_sensor)
- **Flow tests**: Test config and options flows

## Debugging Tests

### Run with debugger
```bash
pytest --pdb  # Drop into debugger on failure
```

### Show local variables on failure
```bash
pytest -l
```

### Show full diff on assertion failures
```bash
pytest -vv
```

## Contributing

When adding new features:
1. Write tests for the new functionality
2. Ensure all existing tests pass
3. Aim for >90% code coverage
4. Follow existing test patterns

## Notes

- Tests use `pytest-homeassistant-custom-component` which provides HA test utilities
- Async tests are handled automatically with `pytest-asyncio`
- Fixtures are defined in `conftest.py` for reuse across test files
- Mock objects prevent actual network calls during testing
