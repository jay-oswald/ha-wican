"""The record of the history catch-up: what ran, why, and how it ended.

The catch-up (history.py) runs in the background: after the push that ended
a silence, when the device is reached, on a follow-up timer, from the Catch
up history button. Before this record the diagnostics showed its last run
only, a run that brought nothing wrote no line, and a trigger that started
no run left no trace. "It filled in the drives for a few days and then
stopped" could not be answered from an installation.

Kept here, per config entry and across restarts of Home Assistant:

- the last runs (HISTORY_LOG_MAX_RUNS): when, why (the trigger), how it
  ended (one word), what was asked of the device, where the device's answer
  ended, what was kept as the next start, the counters, the errors, and
  what the device said about its logger at that moment;
- the triggers that started no run, counted per reason.

One thing is judged here that a run cannot see by itself: a device that
says "nothing more" at a place before the file it is writing
(``ended_early``). Every later pull starts where that one ended and is told
the same, so nothing recorded after that place is ever fetched, and no
error says so. Firmware up to 6.0.0-beta.18 answers like this once its
card holds more than 64 parameter log files. It is logged as a warning,
once per start of Home Assistant, and shown in the diagnostics.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    HISTORY_LOG_MAX_ERRORS,
    HISTORY_LOG_MAX_RUNS,
    HISTORY_LOG_SAVE_DELAY,
    HISTORY_LOG_STORAGE_VERSION,
    HISTORY_OUTCOME_ENDED_EARLY,
    HISTORY_OUTCOME_FAILED,
    HISTORY_OUTCOME_IMPORTED,
    HISTORY_OUTCOME_NO_ROWS,
    HISTORY_OUTCOME_NOT_REACHED,
    HISTORY_OUTCOME_NOTHING,
    HISTORY_OUTCOME_WAITING,
)
from .history import HistorySyncResult, cursor_file_epoch, log_file_epoch

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)

# What a run's record keeps of the device's words about its logger: the
# list of the device's own last requests stays with the last run only
# (diagnostics, ``history_sync.device``).
_DEVICE_KEYS = ("logger", "format", "autopid_log", "storage_ok", "file", "files")


def ended_early(result: HistorySyncResult) -> dict[str, Any] | None:
    """What to say when the device ended a pull before the file it writes.

    A pull the device ends with "nothing more" has read up to the file
    being written: that is the export route's contract. One that ends in
    an older file left rows on the card that no later pull will get.

    Judged on the device's own words only: the file it named before the
    pull, and the cursor it ended the pull with. A file that began during
    the pull is newer than the one it named, never older. Not judged: a
    pull that was cut short on this side (``more_pending``), one whose
    last page did not say "nothing more", and the file path, which has no
    cursor. Returns None when there is nothing to say.
    """
    if not result.ran or result.source != "export" or not result.pull_complete:
        return None
    if result.more_pending:
        return None
    device = result.device if isinstance(result.device, dict) else {}
    writing = log_file_epoch(device.get("file"))
    ended = cursor_file_epoch(result.end_cursor)
    if writing is None or ended is None or ended >= writing:
        return None
    return {
        "device_ended_at": result.end_cursor,
        "device_writes": device.get("file"),
        "files_on_card": device.get("files"),
    }


def run_outcome(result: HistorySyncResult) -> str:
    """One word for how a run ended (the first that applies)."""
    if not result.ran:
        return HISTORY_OUTCOME_NOT_REACHED
    if ended_early(result) is not None:
        return HISTORY_OUTCOME_ENDED_EARLY
    if result.hours_imported or result.hours_from_kept_copy:
        return HISTORY_OUTCOME_IMPORTED
    return _outcome_without_hours(result)


def _outcome_without_hours(result: HistorySyncResult) -> str:
    """The word for a run that reached the device and imported no hour."""
    if result.rows_deferred:
        return HISTORY_OUTCOME_WAITING
    if result.errors:
        return HISTORY_OUTCOME_FAILED
    if not result.rows_fetched:
        return HISTORY_OUTCOME_NO_ROWS
    return HISTORY_OUTCOME_NOTHING


def _device_brief(device: Any) -> dict[str, Any] | None:
    if not isinstance(device, dict):
        return None
    return {key: device.get(key) for key in _DEVICE_KEYS}


def run_record(trigger: str, result: HistorySyncResult, now_ts: float) -> dict[str, Any]:
    """One run as it is kept and shown in the diagnostics."""
    at = result.finished_at if result.finished_at is not None else now_ts
    return {
        "at": dt_util.utc_from_timestamp(at).isoformat(timespec="seconds"),
        "trigger": trigger,
        "outcome": run_outcome(result),
        "source": result.source,
        "asked": result.asked,
        "device_ended_at": result.end_cursor,
        "next_start": result.cursor,
        "pages": result.pages,
        "rows": result.rows_fetched,
        "rows_used": result.rows_used,
        "rows_deferred": result.rows_deferred,
        "rows_rejected": result.rows_rejected,
        "hours_imported": result.hours_imported,
        "hours_from_kept_copy": result.hours_from_kept_copy,
        "sensors": result.pids_imported,
        "sensors_skipped": result.pids_skipped,
        "more_pending": result.more_pending,
        "followup_in": result.followup_in,
        "errors": [str(err) for err in result.errors[:HISTORY_LOG_MAX_ERRORS]],
        "device": _device_brief(result.device),
    }


class HistoryLog:
    """The catch-up's record of one config entry, kept across restarts."""

    def __init__(self, hass: HomeAssistant, entry: MeatPiConfigEntry) -> None:
        """Initialize the record of one config entry (nothing is read yet)."""
        self._title = entry.title
        self._store: Store[dict[str, Any]] = Store(
            hass,
            HISTORY_LOG_STORAGE_VERSION,
            f"{DOMAIN}.history_log_{entry.entry_id}",
        )
        self._runs: list[dict[str, Any]] = []
        self._not_run: dict[str, dict[str, Any]] = {}
        # the first run that ended early, until one reads to the end again
        self._early: dict[str, Any] | None = None
        # said once per start of Home Assistant, not once for all time: the
        # log of the running instance is the one a user looks at
        self._early_warned = False
        # A file is written from the first run on. An entry whose catch-up
        # never ran (a device without a data logger) counts its triggers in
        # memory and gets no file.
        self._on_disk = False
        self._dirty = False

    async def async_load(self) -> None:
        """Read what an earlier run of Home Assistant kept. Never raises."""
        try:
            data = await self._store.async_load()
        except Exception as err:  # an unreadable record starts empty
            _LOGGER.warning("History catch-up: the record could not be read: %s", err)
            return
        if not isinstance(data, dict):
            return
        self._on_disk = True
        runs = data.get("runs")
        if isinstance(runs, list):
            self._runs = [run for run in runs if isinstance(run, dict)][-HISTORY_LOG_MAX_RUNS:]
        not_run = data.get("not_run")
        if isinstance(not_run, dict):
            self._not_run = {
                str(reason): dict(entry)
                for reason, entry in not_run.items()
                if isinstance(entry, dict) and isinstance(entry.get("count"), int)
            }
        early = data.get("ended_early")
        self._early = dict(early) if isinstance(early, dict) else None

    def _data(self) -> dict[str, Any]:
        return {
            "runs": self._runs,
            "not_run": self._not_run,
            "ended_early": self._early,
        }

    def _data_to_save(self) -> dict[str, Any]:
        """What the store writes, asked for at the moment of its write."""
        self._dirty = False
        self._on_disk = True
        return self._data()

    def _schedule_save(self) -> None:
        self._dirty = True
        if self._runs or self._on_disk:
            self._store.async_delay_save(self._data_to_save, HISTORY_LOG_SAVE_DELAY)

    async def async_flush(self) -> None:
        """Write what changed now (the entry is unloaded). Never raises."""
        if not self._dirty or not (self._runs or self._on_disk):
            return
        try:
            await self._store.async_save(self._data())
        except Exception as err:  # the record is for the diagnostics only
            _LOGGER.warning("History catch-up: the record could not be saved: %s", err)
            return
        self._dirty = False
        self._on_disk = True

    async def async_remove(self) -> None:
        """Delete the record (the config entry is removed)."""
        await self._store.async_remove()

    def note_not_run(self, trigger: str, reason: str) -> None:
        """A trigger started no run: count it under its reason."""
        entry = self._not_run.setdefault(reason, {"count": 0})
        entry["count"] += 1
        entry["last"] = dt_util.utcnow().isoformat(timespec="seconds")
        entry["trigger"] = trigger
        _LOGGER.debug(
            "History catch-up for %s: asked for (%s), not run: %s",
            self._title,
            trigger,
            reason,
        )
        self._schedule_save()

    def note_run(self, trigger: str, result: HistorySyncResult) -> dict[str, Any]:
        """Keep one run, say it in the log, and return its record."""
        record = run_record(trigger, result, dt_util.utcnow().timestamp())
        self._runs.append(record)
        del self._runs[:-HISTORY_LOG_MAX_RUNS]
        _LOGGER.debug(
            "History catch-up for %s (%s): %s; asked %s, the device ended at %s, "
            "next start %s; %d row(s) in %d page(s), %d hour(s) imported, "
            "%d row(s) wait for their hour to end; errors: %s",
            self._title,
            trigger,
            record["outcome"],
            record["asked"],
            record["device_ended_at"],
            record["next_start"],
            record["rows"],
            record["pages"],
            record["hours_imported"],
            record["rows_deferred"],
            record["errors"] or "none",
        )
        self._judge_early(result, record)
        self._schedule_save()
        return record

    def _judge_early(self, result: HistorySyncResult, record: dict[str, Any]) -> None:
        early = ended_early(result)
        if early is not None:
            if self._early is None:
                self._early = {"since": record["at"]}
            self._early.update(early, last=record["at"])
            if not self._early_warned:
                self._early_warned = True
                _LOGGER.warning(
                    "History catch-up for %s: the device said it has nothing "
                    "more at %s, but it is writing %s (%s log files on its "
                    "card). What it recorded after that place is not "
                    "fetched. Firmware up to 6.0.0-beta.18 answers like this "
                    "once the card holds more than 64 parameter log files: "
                    "update the device's firmware",
                    self._title,
                    early["device_ended_at"],
                    early["device_writes"],
                    early["files_on_card"],
                )
            return
        if self._early is None or not result.ran or not result.pull_complete:
            return  # nothing to take back, or this run does not say
        self._early = None
        self._early_warned = False
        _LOGGER.info(
            "History catch-up for %s: the device's log is read to its end again",
            self._title,
        )

    def as_dict(self) -> dict[str, Any]:
        """The record for the diagnostics."""
        return {
            "runs": list(self._runs),
            "not_run": {reason: dict(entry) for reason, entry in self._not_run.items()},
            "ended_early": dict(self._early) if self._early is not None else None,
        }


async def async_remove_history_log(
    hass: HomeAssistant,
    entry: MeatPiConfigEntry,
) -> None:
    """Delete the catch-up's record when the config entry is removed."""
    await HistoryLog(hass, entry).async_remove()
