"""The record of the history catch-up (history_log.py).

What ran, why, and how it ended, kept across restarts and shown in the
diagnostics; the triggers that started no run; and the device that says
"nothing more" before the file it is writing (firmware up to 6.0.0-beta.18
with more than 64 parameter log files on its card), which is warned once.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from homeassistant.components.diagnostics import REDACTED
from homeassistant.helpers.storage import Store
import pytest

from custom_components.wican.const import (
    CONF_HISTORY_SYNC,
    DOMAIN,
    HISTORY_LOG_MAX_ERRORS,
    HISTORY_LOG_MAX_RUNS,
    HISTORY_NOT_RUN_OPTION_OFF,
    HISTORY_NOT_RUN_RATE_LIMIT,
    HISTORY_OUTCOME_ENDED_EARLY,
    HISTORY_OUTCOME_FAILED,
    HISTORY_OUTCOME_IMPORTED,
    HISTORY_OUTCOME_NO_ROWS,
    HISTORY_OUTCOME_NOT_REACHED,
    HISTORY_OUTCOME_NOTHING,
    HISTORY_OUTCOME_WAITING,
    HISTORY_TRIGGER_BUTTON,
    HISTORY_TRIGGER_PROBE,
    HISTORY_TRIGGER_PUSH,
)
from custom_components.wican.diagnostics import async_get_config_entry_diagnostics
from custom_components.wican.history import HistorySyncResult
from custom_components.wican.history_log import (
    HistoryLog,
    ended_early,
    run_outcome,
    run_record,
)
from tests.device_sim import MeatPiDeviceSimulator
from tests.test_history_e2e import (  # noqa: F401
    OFFLINE_DRIVE_ROWS,
    _online_device,
    _reconnect_after_gap,
    auto_enable_custom_integrations,
    mock_capability_probe,
    mock_recorder_calls,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

EARLY_WARNING = "said it has nothing more"
STORE_KEY = f"{DOMAIN}.history_log_"

# The simulated device keeps one file (its epoch is the cursor's); a file
# with a later name is the one a real device would be writing by now.
OLD_FILE_EPOCH = 1793900000
NEWER_FILE = "dl_1793900640.jsonl"


def _complete(**fields: Any) -> HistorySyncResult:
    """A run that reached the device and was told "nothing more"."""
    result = HistorySyncResult(
        ran=True,
        source="export",
        pull_complete=True,
        end_cursor=f"{OLD_FILE_EPOCH}:120",
        device={"file": f"dl_{OLD_FILE_EPOCH}.jsonl", "files": 3},
    )
    for key, value in fields.items():
        setattr(result, key, value)
    return result


def _early() -> HistorySyncResult:
    """A run the device ended in an older file than the one it writes."""
    return _complete(device={"file": NEWER_FILE, "files": 81})


# -- the judgement and the words (pure) ------------------------------------


def test_a_pull_that_ends_in_the_file_being_written_is_not_early() -> None:
    """The device's contract: "nothing more" is said in its newest file."""
    assert ended_early(_complete()) is None
    # a file that began during the pull is newer than the one it named
    assert ended_early(_complete(end_cursor="1793900700:0")) is None


def test_a_pull_that_ends_before_the_file_being_written_is_early() -> None:
    """Rows after that place are never fetched: said with the device's words."""
    assert ended_early(_early()) == {
        "device_ended_at": f"{OLD_FILE_EPOCH}:120",
        "device_writes": NEWER_FILE,
        "files_on_card": 81,
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"ran": False},
        {"source": "files"},
        {"pull_complete": False},  # the last page did not say "nothing more"
        {"more_pending": True},  # cut short on this side
        {"end_cursor": None},
        {"end_cursor": "not a cursor"},
        {"device": None},  # the status was not read
        {"device": {"file": None}},
        {"device": {"file": "something.txt"}},
    ],
)
def test_what_is_not_judged_as_early(fields: dict[str, Any]) -> None:
    """Only a finished pull is judged, and only on the device's own words."""
    result = _early()
    for key, value in fields.items():
        setattr(result, key, value)
    assert ended_early(result) is None


@pytest.mark.parametrize(
    ("result", "word"),
    [
        (HistorySyncResult(), HISTORY_OUTCOME_NOT_REACHED),
        (_early(), HISTORY_OUTCOME_ENDED_EARLY),
        (_complete(rows_fetched=4, hours_imported=2), HISTORY_OUTCOME_IMPORTED),
        (_complete(hours_from_kept_copy=1), HISTORY_OUTCOME_IMPORTED),
        (_complete(rows_fetched=4, rows_deferred=4), HISTORY_OUTCOME_WAITING),
        (_complete(errors=["recorder query failed: x"]), HISTORY_OUTCOME_FAILED),
        (_complete(), HISTORY_OUTCOME_NO_ROWS),
        (_complete(rows_fetched=4), HISTORY_OUTCOME_NOTHING),
    ],
)
def test_outcome_words(result: HistorySyncResult, word: str) -> None:
    """One word per run, the first that applies."""
    assert run_outcome(result) == word


def test_a_run_record_holds_what_was_asked_and_answered() -> None:
    """The three places of a pull, the counters, and the first errors only."""
    result = _complete(
        asked="1793899000",
        cursor="1793900000:60",
        pages=2,
        rows_fetched=7,
        hours_imported=3,
        pids_imported=2,
        errors=[f"error {i}" for i in range(HISTORY_LOG_MAX_ERRORS + 3)],
        finished_at=1793900900.0,
    )
    result.device = {
        "file": f"dl_{OLD_FILE_EPOCH}.jsonl",
        "files": 3,
        "format": "jsonl",
        "export": {"recent": [{"peer": "10.0.0.2"}]},
    }

    record = run_record(HISTORY_TRIGGER_PUSH, result, 0.0)

    assert record["at"] == "2026-11-05T17:48:20+00:00"
    assert record["trigger"] == HISTORY_TRIGGER_PUSH
    assert record["outcome"] == HISTORY_OUTCOME_IMPORTED
    assert record["asked"] == "1793899000"
    assert record["device_ended_at"] == f"{OLD_FILE_EPOCH}:120"
    assert record["next_start"] == "1793900000:60"
    assert (record["pages"], record["rows"], record["hours_imported"]) == (2, 7, 3)
    assert len(record["errors"]) == HISTORY_LOG_MAX_ERRORS
    # the device's own list of requests stays with the last run only
    assert record["device"] == {
        "logger": None,
        "format": "jsonl",
        "autopid_log": None,
        "storage_ok": None,
        "file": f"dl_{OLD_FILE_EPOCH}.jsonl",
        "files": 3,
    }


# -- the record (kept across restarts) ---------------------------------------


async def test_the_last_runs_are_kept_across_a_restart(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The newest runs and the counted triggers come back from disk."""
    log = HistoryLog(hass, mock_config_entry)
    await log.async_load()
    for index in range(HISTORY_LOG_MAX_RUNS + 5):
        log.note_run(HISTORY_TRIGGER_PUSH, _complete(rows_fetched=index))
    log.note_not_run(HISTORY_TRIGGER_PUSH, HISTORY_NOT_RUN_RATE_LIMIT)
    log.note_not_run(HISTORY_TRIGGER_PROBE, HISTORY_NOT_RUN_RATE_LIMIT)
    await log.async_flush()

    again = HistoryLog(hass, mock_config_entry)
    await again.async_load()
    record = again.as_dict()

    assert len(record["runs"]) == HISTORY_LOG_MAX_RUNS
    assert record["runs"][0]["rows"] == 5  # the oldest five fell out
    assert record["runs"][-1]["rows"] == HISTORY_LOG_MAX_RUNS + 4
    not_run = record["not_run"][HISTORY_NOT_RUN_RATE_LIMIT]
    assert not_run["count"] == 2
    assert not_run["trigger"] == HISTORY_TRIGGER_PROBE
    assert STORE_KEY + mock_config_entry.entry_id in hass_storage


async def test_an_entry_whose_catch_up_never_ran_gets_no_file(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """A device without a data logger counts its triggers in memory only."""
    log = HistoryLog(hass, mock_config_entry)
    await log.async_load()
    log.note_not_run(HISTORY_TRIGGER_PUSH, HISTORY_NOT_RUN_OPTION_OFF)
    await log.async_flush()

    assert log.as_dict()["not_run"][HISTORY_NOT_RUN_OPTION_OFF]["count"] == 1
    assert STORE_KEY + mock_config_entry.entry_id not in hass_storage


async def test_a_record_of_another_shape_starts_empty(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """What cannot be read as a record is not carried on."""
    hass_storage[STORE_KEY + mock_config_entry.entry_id] = {
        "version": 1,
        "key": STORE_KEY + mock_config_entry.entry_id,
        "data": {
            "runs": ["not a run", {"outcome": "imported"}],
            "not_run": {"rate_limited": {"count": "many"}, "short_wake": {"count": 2}},
            "ended_early": "yes",
        },
    }
    log = HistoryLog(hass, mock_config_entry)
    await log.async_load()

    assert log.as_dict() == {
        "runs": [{"outcome": "imported"}],
        "not_run": {"short_wake": {"count": 2}},
        "ended_early": None,
    }


async def test_a_record_that_cannot_be_read_or_written_harms_nothing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The record is for the diagnostics: its storage never breaks a run."""
    log = HistoryLog(hass, mock_config_entry)
    with patch.object(Store, "async_load", side_effect=OSError("disk")):
        await log.async_load()
    assert log.as_dict()["runs"] == []
    assert "the record could not be read: disk" in caplog.text

    log.note_run(HISTORY_TRIGGER_PUSH, _complete())
    with patch.object(Store, "async_save", side_effect=OSError("full")):
        await log.async_flush()
    assert len(log.as_dict()["runs"]) == 1
    assert "the record could not be saved: full" in caplog.text
    assert STORE_KEY + mock_config_entry.entry_id not in hass_storage
    # written at the next chance
    await log.async_flush()
    assert STORE_KEY + mock_config_entry.entry_id in hass_storage


async def test_an_early_end_is_warned_once_and_taken_back(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One warning however often it happens; one line when it is over."""
    log = HistoryLog(hass, mock_config_entry)
    await log.async_load()
    with caplog.at_level(logging.DEBUG, logger="custom_components.wican.history_log"):
        log.note_run(HISTORY_TRIGGER_PUSH, _early())
        log.note_run(HISTORY_TRIGGER_PUSH, _early())
        # a run that did not reach the device says nothing about it
        log.note_run(HISTORY_TRIGGER_PUSH, HistorySyncResult())

        warnings = [
            rec for rec in caplog.records if rec.levelno == logging.WARNING and EARLY_WARNING in rec.getMessage()
        ]
        assert len(warnings) == 1
        assert NEWER_FILE in warnings[0].getMessage()
        assert "81 log files" in warnings[0].getMessage()
        early = log.as_dict()["ended_early"]
        assert early is not None
        assert early["device_writes"] == NEWER_FILE
        assert early["since"] <= early["last"]

        # a restart of Home Assistant: the state is kept, the warning is
        # said again in the new log
        await log.async_flush()
        again = HistoryLog(hass, mock_config_entry)
        await again.async_load()
        assert again.as_dict()["ended_early"] == early
        again.note_run(HISTORY_TRIGGER_PROBE, _early())
        assert sum(EARLY_WARNING in rec.getMessage() for rec in caplog.records) == 2

        again.note_run(HISTORY_TRIGGER_PUSH, _complete(device={"file": NEWER_FILE}, end_cursor="1793900640:9"))
        assert again.as_dict()["ended_early"] is None
        assert "read to its end again" in caplog.text
    # every run left a debug line with its trigger and its outcome
    assert caplog.text.count("History catch-up for") >= 5


# -- end to end with the simulated device --------------------------------------


async def test_a_run_is_recorded_with_its_trigger_and_shown_in_diagnostics(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """The pull at a car's return: why it ran, what was asked, what came."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")

    await _reconnect_after_gap(sim)

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    history = diagnostics["history_sync"]
    pushed = [run for run in history["runs"] if run["trigger"] == HISTORY_TRIGGER_PUSH]
    assert len(pushed) == 1
    run = pushed[0]
    assert run["outcome"] == HISTORY_OUTCOME_IMPORTED
    assert run["source"] == "export"
    assert run["asked"] == sim.api.export_calls[0]
    cursor = f"{sim.api.export_file_epoch}:{len(OFFLINE_DRIVE_ROWS)}"
    assert run["device_ended_at"] == cursor
    assert run["next_start"] == cursor
    assert (run["rows"], run["hours_imported"], run["sensors"]) == (4, 3, 2)
    assert run["errors"] == []
    # the run at the start (the device was reached) is on record too
    assert history["runs"][0]["trigger"] == HISTORY_TRIGGER_PROBE
    assert history["marks"]["cursor"] == cursor
    assert history["marks"]["watermark"] > 0
    assert history["ended_early"] is None
    assert history["end_cursor"] == cursor
    assert history["pull_complete"] is True


async def test_a_reader_from_outside_the_home_network_is_hidden_in_diagnostics(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """The device's list of its readers: a VPN or public address is redacted."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    sim.api.logger_extra["export"] = {
        "reads": 4,
        "recent": [
            {"route": "export", "rows": 4, "peer": "192.168.1.20"},
            {"route": "gpx", "rows": 0, "peer": "100.101.102.103"},
            {"route": "export", "rows": 0, "peer": "8.8.8.8"},
            {"route": "export", "rows": 0, "peer": ""},
            "not an entry",
        ],
    }

    await _reconnect_after_gap(sim)

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    history = diagnostics["history_sync"]
    export = history["device"]["export"]
    assert export["reads"] == 4
    assert export["recent"][0] == {"route": "export", "rows": 4, "peer": "192.168.1.20"}
    assert [read["peer"] if isinstance(read, dict) else read for read in export["recent"]] == [
        "192.168.1.20",
        REDACTED,
        REDACTED,
        "",
        "not an entry",
    ]
    # what a kept run says of the device does not carry the list
    assert "export" not in history["runs"][-1]["device"]


async def test_the_button_names_its_run(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """A run asked for by hand is told from one the integration started."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    entity_id = f"button.{sim.entry.title.lower().replace(' ', '_')}_catch_up_history"

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    runs = sim.entry.runtime_data.history_log.as_dict()["runs"]
    assert runs[-1]["trigger"] == HISTORY_TRIGGER_BUTTON
    assert runs[-1]["outcome"] == HISTORY_OUTCOME_IMPORTED


async def test_a_trigger_inside_the_rate_limit_is_counted(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """A second return right after a run starts none: it is on record."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    await _reconnect_after_gap(sim)
    runs_before = len(sim.entry.runtime_data.history_log.as_dict()["runs"])

    sim.go_stale()
    await sim.push_and_settle(sim.status())

    record = sim.entry.runtime_data.history_log.as_dict()
    assert len(record["runs"]) == runs_before
    not_run = record["not_run"][HISTORY_NOT_RUN_RATE_LIMIT]
    assert not_run["count"] == 1
    assert not_run["trigger"] == HISTORY_TRIGGER_PUSH


async def test_the_option_off_is_counted_and_keeps_no_file(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    hass_storage: dict[str, Any],
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """With the catch-up switched off a return is counted, nothing is kept."""
    sim = MeatPiDeviceSimulator.from_preset(hass, hass_client, "wican_pro_v6")
    sim.attach_api(aioclient_mock)
    await sim.async_setup(options={CONF_HISTORY_SYNC: False})
    await sim.push_and_settle({**sim.status(), **sim.pids({"SOC": 71})})

    await _reconnect_after_gap(sim)

    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    history = diagnostics["history_sync"]
    assert history["runs"] == []
    assert history["not_run"][HISTORY_NOT_RUN_OPTION_OFF]["count"] >= 1
    assert "ran" not in history  # no run since Home Assistant started
    await hass.config_entries.async_unload(sim.entry.entry_id)
    assert STORE_KEY + sim.entry.entry_id not in hass_storage


async def test_a_device_that_was_not_reached_is_on_record(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """A pull that failed leaves its reason, where it left nothing before."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    sim.api.mode = "offline"

    sim.go_stale()
    sim.entry.runtime_data.last_history_sync = 0.0
    await sim.push_and_settle(sim.status())

    run = sim.entry.runtime_data.history_log.as_dict()["runs"][-1]
    assert run["trigger"] == HISTORY_TRIGGER_PUSH
    assert run["outcome"] == HISTORY_OUTCOME_NOT_REACHED
    assert any("fetch failed" in err for err in run["errors"])


async def test_a_device_that_ends_before_its_newest_file_is_warned_once(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Firmware up to 6.0.0-beta.18 with more than 64 log files on its card.

    The device answers "no rows, nothing more" at the end of an old file
    while it writes a newer one. Until this record nothing said so.
    """
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    sim.api.active_log_file = NEWER_FILE
    sim.api.logger_extra["files"] = 81

    await _reconnect_after_gap(sim)
    await _reconnect_after_gap(sim)

    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING and EARLY_WARNING in rec.getMessage()]
    assert len(warnings) == 1
    assert sim.entry.title in warnings[0].getMessage()
    assert NEWER_FILE in warnings[0].getMessage()
    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    history = diagnostics["history_sync"]
    assert history["runs"][-1]["outcome"] == HISTORY_OUTCOME_ENDED_EARLY
    assert history["ended_early"]["device_writes"] == NEWER_FILE
    assert history["ended_early"]["files_on_card"] == 81

    # the device reads to its newest file again (its firmware was updated)
    sim.api.export_file_epoch = 1793900640
    await _reconnect_after_gap(sim)

    assert "read to its end again" in caplog.text
    record = sim.entry.runtime_data.history_log.as_dict()
    assert record["ended_early"] is None
    assert record["runs"][-1]["outcome"] != HISTORY_OUTCOME_ENDED_EARLY


async def test_the_record_outlasts_a_reload_and_goes_with_the_entry(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    hass_storage: dict[str, Any],
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """Kept when the entry is set up again, deleted when it is removed."""
    sim = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    await _reconnect_after_gap(sim)
    key = STORE_KEY + sim.entry.entry_id

    await hass.config_entries.async_reload(sim.entry.entry_id)
    await hass.async_block_till_done()

    assert key in hass_storage
    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    triggers = [run["trigger"] for run in diagnostics["history_sync"]["runs"]]
    assert HISTORY_TRIGGER_PUSH in triggers

    await hass.config_entries.async_remove(sim.entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage
