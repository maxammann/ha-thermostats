"""Verify the active setpoint independently of the valve's stored weekly plan."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .schedule import temperature_at

CHECK_AFTER = timedelta(minutes=5)
WARN_AFTER = timedelta(minutes=10)
WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")


def _report_time(payload: dict, received: datetime) -> datetime | None:
    """Use Zigbee2MQTT's optional last_seen to reject cached confirmations."""
    if "last_seen" not in payload:
        return received
    raw = payload["last_seen"]
    try:
        if type(raw) in (float, int):
            stamp = datetime.fromtimestamp(raw / 1000 if raw > 1e11 else raw, timezone.utc)
        else:
            stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None or stamp > received + timedelta(minutes=1):
            return None
        return min(stamp, received)
    except (ValueError, TypeError, OSError, OverflowError):
        return None


@dataclass(frozen=True)
class ScheduleWarning:
    scheduled: float
    reported: float
    matching_days: tuple[str, ...]

    def message(self) -> str:
        message = (
            f"Das Ventil meldet im Automatikmodus {self.reported:g} °C. "
            f"Im Wochenplan stehen {self.scheduled:g} °C."
        )
        if self.matching_days:
            message += (
                f" Dieser Sollwert passt zur gleichen Uhrzeit an folgenden Tagen "
                f"({', '.join(self.matching_days)}). Möglicherweise stimmt der Wochentag am Ventil nicht."
            )
        return message


class ScheduleCheck:
    """Track one mismatch per room. A read request alone cannot confirm it."""

    def __init__(self) -> None:
        self.warning: ScheduleWarning | None = None
        self.target: float | None = None
        self.target_at: datetime | None = None
        self.auto_at: datetime | None = None
        self.confirmed_at: datetime | None = None
        self._slot: tuple[date, float] | None = None
        self._since: datetime | None = None
        self._query_at: datetime | None = None

    def observe(self, payload: dict, received: datetime) -> None:
        stamp = _report_time(payload, received)
        if stamp is None:
            return
        if payload.get("system_mode") == "auto" and (self.auto_at is None or stamp > self.auto_at):
            self.auto_at = stamp
        if self.target_at and stamp <= self.target_at:
            return
        try:
            target = float(payload["occupied_heating_setpoint"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        if 4 <= target <= 35:
            self.target, self.target_at = target, stamp
            # A bridge restart needs stronger evidence than an advisory.
            self.confirmed_at = (
                stamp if "last_seen" in payload and payload.get("system_mode") == "auto" else None
            )

    def check(self, week: dict, now: datetime, local: datetime, enabled: bool) -> bool:
        """Return whether the coordinator should issue a read-only query."""
        expected = temperature_at(week, local)
        if not enabled:
            self.target = None
            self.target_at = self.auto_at = None
            self.confirmed_at = None
        if self.target is None or abs(self.target - expected) < 0.26:
            self._slot = None
            self._since = self._query_at = None
            self.warning = None
            return False
        slot = (local.date(), expected)
        if slot != self._slot:
            self._slot, self._since = slot, now
            self._query_at = None
            self.warning = None
        if self._since is None or now - self._since < CHECK_AFTER:
            return False

        # A /get can elicit separate responses for mode and target. Require
        # both to be newer than the query before describing a schedule fault.
        if (
            self._query_at and self.target_at and self.auto_at
            and min(self.target_at, self.auto_at) > self._query_at
        ):
            if now - self._since >= WARN_AFTER:
                monday = local - timedelta(days=local.weekday())
                matches = tuple(
                    day for index, day in enumerate(WEEKDAYS)
                    if index != local.weekday()
                    and abs(temperature_at(week, monday + timedelta(days=index)) - self.target) < 0.26
                )
                self.warning = ScheduleWarning(expected, self.target, matches)
            return False
        if self._query_at is None or now - self._query_at >= CHECK_AFTER:
            self._query_at = now
            return True
        return False
