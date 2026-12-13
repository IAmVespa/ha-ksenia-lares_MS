"""The Ksenia Lares data update coordinators."""
from datetime import datetime, timedelta, timezone
import logging
import async_timeout

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .base import LaresBase
from .const import (
    DEFAULT_TIMEOUT,
    DATA_PARTITIONS,
    DATA_ZONES,
    DATA_OUTPUTS,
    DATA_STATUS,
    DATA_FAULTS,
    DATA_LOGS,
    DATA_LOG_NEW,
    DATA_CLOCK,
    DEFAULT_SCAN_INTERVAL,
    DIAGNOSTICS_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


async def _async_fetch_optional(name, fetch):
    """Fetch optional data separately, so a failure cannot block other data.

    Returns None when the data is slow or malformed; the dependent entities
    then become unavailable while the rest keeps updating.
    """
    try:
        async with async_timeout.timeout(DEFAULT_TIMEOUT):
            return await fetch()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Failed to update %s: %s", name, type(err).__name__)
        return None


MAX_STATE_LENGTH = 255  # Home Assistant limit for a state string.


def log_entry_text(entry: dict) -> str:
    """Readable one-line text of a log entry, e.g. 'Disinserimento · Zone A · User'."""
    parts = (entry["event"], entry["generator"], entry["means"])
    return " · ".join(part for part in parts if part)[:MAX_STATE_LENGTH]


def log_entry_attributes(entry: dict) -> dict:
    """Attributes shared by the log event entity and the last-event sensor."""
    return {
        "description": entry["event"],
        "generator": entry["generator"],
        "means": entry["means"],
        "panel_date": entry["date"],
        "panel_time": entry["time"],
        "log_id": entry["id"],
        "log_type": entry["type"],
    }


def _log_key(entry: dict) -> tuple:
    return (entry["id"], entry["date"], entry["time"])


def _log_timestamp(entry: dict) -> datetime | None:
    """Panel-local time of a log entry, or None if it cannot be parsed."""
    try:
        return datetime.strptime(f"{entry['date']} {entry['time']}", "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None


def _with_drift(clock: dict | None) -> dict | None:
    """Add the panel clock drift (seconds, panel minus Home Assistant local time).

    The panel timestamp is its local wall-clock time encoded as UTC, so it is
    compared with Home Assistant's local time, both without time zone.
    """
    if not clock or clock.get("timestamp") is None:
        return clock
    panel = datetime.fromtimestamp(clock["timestamp"], timezone.utc).replace(tzinfo=None)
    local_now = dt_util.now().replace(tzinfo=None, microsecond=0)
    return {
        **clock,
        "drift": round((panel - local_now).total_seconds()),
        "panel_time": panel.isoformat(),
    }


class LaresDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinate the alarm data updates (zones, partitions, outputs)."""

    def __init__(self, hass: HomeAssistant, client: LaresBase, scan_interval: int = DEFAULT_SCAN_INTERVAL) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            name="Ksenia Lares",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = client
        self._log_seen: set[tuple] = set()
        self._log_newest: datetime | None = None

    async def _async_update_data(self) -> dict:
        """Fetch data from Ksenia Lares client."""
        async with async_timeout.timeout(DEFAULT_TIMEOUT):
            zones = await self.client.zones()
            partitions = await self.client.partitions()

        # Every poll: events must be caught before newer ones push them out of log10.
        logs = await _async_fetch_optional("logs", self.client.logs)

        return {
            DATA_ZONES: zones,
            DATA_PARTITIONS: partitions,
            DATA_OUTPUTS: await _async_fetch_optional("outputs", self.client.outputs),
            DATA_LOGS: logs,
            DATA_LOG_NEW: self._new_log_entries(logs),
        }

    def _new_log_entries(self, entries: list[dict] | None) -> list[dict]:
        """Return log entries not seen in earlier polls, oldest first.

        The first non-empty read is history and returns nothing: during setup
        the panel can answer a concurrent request with an empty log, which must
        not make the next read look like ten new entries. Log ids are not
        reliably increasing, so an entry is new when its (id, date, time) was
        not seen and it is not older than the newest entry already seen.
        """
        if not entries:
            return []

        new = []
        if self._log_seen:
            for entry in reversed(entries):
                if _log_key(entry) in self._log_seen:
                    continue
                ts = _log_timestamp(entry)
                if ts is None or self._log_newest is None or ts >= self._log_newest:
                    new.append(entry)

        # Older entries are excluded by the timestamp check, so remembering
        # only the current window keeps this set small.
        self._log_seen = {_log_key(entry) for entry in entries}
        stamps = [ts for ts in map(_log_timestamp, entries) if ts is not None]
        if stamps:
            self._log_newest = max([*stamps, self._log_newest] if self._log_newest else stamps)

        return new


class LaresDiagnosticsCoordinator(DataUpdateCoordinator):
    """Coordinate the slow panel diagnostics (temperatures, voltages, faults, clock).

    Kept separate from the alarm coordinator so that slow or stalled
    diagnostics requests never delay publication of zone and partition
    updates. The values change slowly, and the panel's own web UI also polls
    faults less often than zones.
    """

    def __init__(self, hass: HomeAssistant, client: LaresBase) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            name="Ksenia Lares diagnostics",
            update_interval=DIAGNOSTICS_SCAN_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self) -> dict:
        """Fetch panel status, faults and clock; each one may be missing (None)."""
        return {
            DATA_STATUS: await _async_fetch_optional("status", self.client.lares_status),
            DATA_FAULTS: await _async_fetch_optional("faults", self.client.faults),
            DATA_CLOCK: _with_drift(await _async_fetch_optional("clock", self.client.panel_clock)),
        }
