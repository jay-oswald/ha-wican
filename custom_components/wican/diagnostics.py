"""Diagnostics platform for WiCAN integration."""

from __future__ import annotations

from ipaddress import ip_address
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_TOKEN, CONF_WEBHOOK_ID
from homeassistant.helpers import entity_registry as er

from .const import CONF_READS_PUSH_REPLY
from .device_tls import entry_fingerprint, format_fingerprint
from .history import HistorySync

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import MeatPiConfigEntry
    from .history import HistorySyncResult

# webhook_url embeds the webhook secret in its path; vpn_ip can be a
# publicly routable address for the device; the token is the app token of
# a device with an admin password (the password itself is never stored).
TO_REDACT = {CONF_WEBHOOK_ID, CONF_TOKEN, "webhook_url", "vpn_ip"}

# Entity attributes dumped with each state: the device tracker carries the
# vehicle's location, which HA treats as sensitive in diagnostics.
ATTRIBUTES_TO_REDACT = {"latitude", "longitude"}


async def _history_sync_diagnostics(
    hass: HomeAssistant, config_entry: MeatPiConfigEntry,
) -> dict[str, Any] | None:
    """Summarize the history catch-up for diagnostics.

    The last run since Home Assistant started, in full (its counters and
    what the device said about its logger, with the device's own list of
    the last requests it answered); then what is kept across restarts:
    the marks the next run starts from, and the record of the last runs
    and of the triggers that started none (history_log.py). None for an
    entry whose catch-up never ran and was never asked for.
    """
    runtime = config_entry.runtime_data
    result = runtime.last_history_result
    record = runtime.history_log.as_dict() if runtime.history_log is not None else {}
    if result is None and not any(record.values()):
        return None
    summary: dict[str, Any] = {} if result is None else _last_run(result)
    sync = HistorySync(hass, config_entry)
    summary.update(
        {
            "followup_due": runtime.history_followup_due,
            "followups_in_a_row": runtime.history_followups,
            "marks": {
                "watermark": await sync.async_get_watermark(),
                "cursor": await sync.async_get_cursor(),
            },
            "runs": record.get("runs", []),
            "not_run": record.get("not_run", {}),
            "ended_early": record.get("ended_early"),
        },
    )
    return summary


def _last_run(result: HistorySyncResult) -> dict[str, Any]:
    """The counters of the last run since Home Assistant started."""
    return {
        "ran": result.ran,
        "source": result.source,
        "pages": result.pages,
        "rows_fetched": result.rows_fetched,
        "rows_used": result.rows_used,
        "rows_rejected": result.rows_rejected,
        "rows_deferred": result.rows_deferred,
        "hours_imported": result.hours_imported,
        "hours_skipped_existing": result.hours_skipped_existing,
        "hours_overwritten_live": result.hours_overwritten_live,
        "hours_from_kept_copy": result.hours_from_kept_copy,
        "states": result.states,
        "pids_imported": result.pids_imported,
        "pids_skipped": result.pids_skipped,
        "errors": list(result.errors),
        "watermark": result.watermark,
        "asked": result.asked,
        "end_cursor": result.end_cursor,
        "pull_complete": result.pull_complete,
        "cursor": result.cursor,
        "more_pending": result.more_pending,
        "followup_in": result.followup_in,
        "finished_at": result.finished_at,
        "device": _device_shown(result.device),
    }


def _device_shown(device: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the device said about its logger, a reader from outside hidden.

    `export.recent` (firmware after 6.0.0-beta.18) names who fetched the log.
    An address of the home network stays, like the device's own: it tells
    two readers apart. A VPN or public address is redacted, like `vpn_ip`.
    """
    export = device.get("export") if isinstance(device, dict) else None
    recent = export.get("recent") if isinstance(export, dict) else None
    if device is None or export is None or not isinstance(recent, list):
        return device
    shown = [
        {**read, "peer": _peer_shown(read.get("peer"))}
        if isinstance(read, dict)
        else read
        for read in recent
    ]
    return {**device, "export": {**export, "recent": shown}}


def _peer_shown(peer: Any) -> Any:
    try:
        home = ip_address(str(peer)).is_private
    except ValueError:
        return peer
    return peer if home else REDACTED


def _trouble_code_diagnostics(config_entry: MeatPiConfigEntry) -> dict[str, Any]:
    """The car's trouble codes: the device's last report as it came.

    It holds codes, their descriptions and the time of the scan, nothing
    secret.
    """
    runtime = config_entry.runtime_data
    trouble_codes = runtime.trouble_codes
    fetched_at = trouble_codes.fetched_at if trouble_codes is not None else None
    return {
        "supported": runtime.capabilities.trouble_codes,
        "fetched_at": fetched_at.isoformat() if fetched_at is not None else None,
        "report": trouble_codes.raw if trouble_codes is not None else None,
    }


def _push_reply_diagnostics(config_entry: MeatPiConfigEntry) -> dict[str, Any]:
    """Summarize the settings handed to the device in push replies.

    A revision is a short hash of one set of webhook settings: it names
    the set without giving away the webhook address in it.
    """
    runtime = config_entry.runtime_data
    state = runtime.push_reply
    return {
        "device_reads_replies": bool(
            config_entry.data.get(CONF_READS_PUSH_REPLY),
        ),
        "reported_revision": state.reported_rev,
        "wanted_revision": state.wanted_rev,
        "reply_bodies_sent": state.bodies_sent,
        "last_reply_body": state.last_body_at,
        "registration_failed": runtime.registration_failed,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: MeatPiConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = config_entry.runtime_data.coordinator
    fingerprint = entry_fingerprint(config_entry)

    # Redact sensitive data
    entry_data = async_redact_data(dict(config_entry.data), TO_REDACT)

    # Collect THIS entry's entity states via the registry: a name-prefix
    # match would leak sibling devices' states in multi-car installs and
    # miss everything once the entry is renamed.
    wican_entities = {}
    registry = er.async_get(hass)
    for registry_entry in er.async_entries_for_config_entry(
        registry, config_entry.entry_id,
    ):
        state = hass.states.get(registry_entry.entity_id)
        if state is None:
            continue
        wican_entities[state.entity_id] = {
            "state": state.state,
            "attributes": async_redact_data(
                dict(state.attributes), ATTRIBUTES_TO_REDACT,
            ),
        }

    return {
        "entry": {
            "title": config_entry.title,
            "entry_id": config_entry.entry_id,
            "unique_id": config_entry.unique_id,
            "data": entry_data,
            "options": dict(config_entry.options),
        },
        "device_info": {
            "device_type": config_entry.data.get("device_type"),
            "profile_model": config_entry.runtime_data.device_profile.model,
            "fw_version": config_entry.data.get("fw_version"),
            "hw_version": config_entry.data.get("hw_version"),
            "device_id": config_entry.data.get("device_id"),
            "git_version": config_entry.data.get("git_version"),
            "mdns": config_entry.data.get("mdns"),
            "host": config_entry.data.get("host"),
            "ip": config_entry.data.get("ip"),
        },
        "capabilities": {
            "api_level": config_entry.runtime_data.capabilities.api_level,
            "components": sorted(config_entry.runtime_data.capabilities.components),
        },
        # The device's admin password: whether Home Assistant holds an app
        # token for it, and whether the device last asked for one (a 401).
        "auth": {
            "token_stored": bool(config_entry.data.get(CONF_TOKEN)),
            "auth_required": config_entry.runtime_data.auth_required,
        },
        # The device's encrypted connection: whether Home Assistant keeps
        # the device's certificate (it then speaks https to that one only),
        # its SHA-256 to compare with the device's own page (no secret),
        # and whether the device last showed another one.
        "tls": {
            "certificate_kept": fingerprint is not None,
            "fingerprint": format_fingerprint(fingerprint) if fingerprint else None,
            "certificate_changed": config_entry.runtime_data.certificate_changed,
        },
        "history_sync": await _history_sync_diagnostics(hass, config_entry),
        "push_reply": _push_reply_diagnostics(config_entry),
        "trouble_codes": _trouble_code_diagnostics(config_entry),
        "runtime_data": {
            "webhook_id": "**REDACTED**",
            "post_interval": config_entry.runtime_data.post_interval,
            "device_host": config_entry.runtime_data.device_host,
            "device_ip": config_entry.runtime_data.device_ip,
        },
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "device_online": coordinator.device_online,
            "last_push": coordinator.last_push.isoformat()
            if coordinator.last_push
            else None,
            "keep_last_values": coordinator.keep_last_values,
            "update_interval": str(coordinator.update_interval)
            if coordinator.update_interval
            else None,
            "data_keys": list(coordinator.data.keys()) if coordinator.data else [],
        },
        "entities": wican_entities,
        "entity_count": len(wican_entities),
    }
