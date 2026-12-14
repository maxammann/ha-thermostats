"""Pure mode state machine; Home Assistant and MQTT are only adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Any


MODE_TIMEOUT = timedelta(hours=2)
RETRY = timedelta(minutes=5)


def _sample_time(report: dict, received: datetime) -> datetime | None:
    """Prefer Z2M's optional last Zigbee message time over MQTT replay time."""
    if "last_seen" not in report:
        return received
    value = report["last_seen"]
    try:
        if type(value) in (float, int):
            stamp = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        else:
            stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp > received + timedelta(minutes=1):
            return None
        return min(stamp, received)
    except (ValueError, TypeError, OSError, OverflowError):
        return None


@dataclass(frozen=True)
class Pending:
    value: str | float
    since: datetime
    retry_at: datetime


@dataclass(frozen=True)
class Command:
    payload: dict[str, Any]
    reason: str


class RoomController:
    """Keep the TRV in native Auto except for bounded manual/away/pause states.

    A mode transition is treated as a physical button press only if it was not
    requested by this controller. MQTT carries no origin on state reports, so
    the integration requires a single software writer for each valve.
    """

    DEFAULT_MANUAL_MINUTES = 180

    def __init__(
        self,
        *,
        manual_minutes: int = DEFAULT_MANUAL_MINUTES,
        away_temperature: float = 16.0,
        manual_until: datetime | None = None,
        off_on_report_loss: bool = False,
    ) -> None:
        self.manual_duration = timedelta(minutes=manual_minutes)
        self.away_temperature = away_temperature
        self.manual_until = manual_until
        self.observed_mode: str | None = None
        self.observed_target: float | None = None
        self.vacation = False
        self.paused = False
        self.pause_temperature: float | None = None
        self.pending_mode: Pending | None = None
        self.pending_target: Pending | None = None
        self.last_mode_report: datetime | None = None
        self.started: datetime | None = None
        self.off_on_report_loss = off_on_report_loss
        self.stop_reason: str | None = None

    def set_flags(
        self,
        *,
        vacation: bool,
        paused: bool,
        fallback_temperature: float,
    ) -> None:
        if vacation and not self.vacation:
            self.manual_until = None
        if paused and not self.paused:
            self.pause_temperature = self.observed_target or fallback_temperature
            self.manual_until = None
        if not paused:
            self.pause_temperature = None
        self.vacation = vacation
        self.paused = paused

    def observe(self, report: dict[str, Any], now: datetime) -> None:
        """Consume a Zigbee2MQTT state report, including partial reports."""
        stamp = _sample_time(report, now)
        if (
            stamp is None
            or now - stamp >= MODE_TIMEOUT
            or (self.last_mode_report and stamp < self.last_mode_report)
            or ("last_seen" in report and stamp == self.last_mode_report)
        ):
            return
        raw_mode = report.get("system_mode")
        if raw_mode in ("auto", "heat", "off"):
            mode = str(raw_mode)
            # A late Heat report can be the result of a cancelled pause or
            # vacation. Wait for the corrective Auto acknowledgement before
            # interpreting another Auto -> Heat as a button press.
            if mode != "heat":
                self.manual_until = None
            elif (
                self.observed_mode == "auto"
                and self.mode_fresh(now)
                and self.stop_reason is None
                and self.pending_mode is None
                and not (self.vacation or self.paused)
            ):
                self.manual_until = now + self.manual_duration
            if self.pending_mode and self.pending_mode.value == mode:
                self.pending_mode = None
            self.observed_mode = mode
            self.last_mode_report = stamp

        raw_target = report.get("occupied_heating_setpoint")
        if raw_target is not None:
            try:
                target = float(raw_target)
            except (TypeError, ValueError):
                return
            if not math.isfinite(target) or not 4 <= target <= 35:
                return
            self.observed_target = target
            if self.pending_target and abs(target - self.pending_target.value) < 0.26:
                self.pending_target = None

    def mode_fresh(self, now: datetime) -> bool:
        return self.last_mode_report is not None and now - self.last_mode_report < MODE_TIMEOUT

    def report_problem(self, now: datetime) -> str | None:
        """Check both total silence and telemetry that never confirms a write."""
        reference = self.last_mode_report or self.started
        if reference is not None and now - reference >= MODE_TIMEOUT:
            return "mode_timeout"
        if self.last_mode_report is not None:
            if self.pending_mode and now - self.pending_mode.since >= RETRY:
                return "mode_unconfirmed"
            if self.pending_target and now - self.pending_target.since >= RETRY:
                return "target_unconfirmed"
        return None

    def status_reason(self, now: datetime) -> str:
        """Explain the policy selecting the mode, independently of MQTT lag."""
        if self.stop_reason:
            return "stopped"
        if not self.mode_fresh(now) or self.report_problem(now):
            return "waiting"
        return self._policy(now)

    def _policy(self, now: datetime) -> str:
        if self.vacation:
            return "vacation"
        if self.paused:
            return "paused"
        if self.manual_until is not None and now < self.manual_until:
            return "manual"
        return "schedule"

    def reconcile(self, now: datetime) -> list[Command]:
        """Return only commands needed to reach the current policy."""
        if self.manual_until is not None and now >= self.manual_until:
            self.manual_until = None
        if self.started is None:
            self.started = now

        # A sleeping valve may not answer the initial state query. Still send
        # the policy mode so an old Heat setting cannot persist indefinitely.
        # Back off while its mode is unknown to avoid flooding Zigbee2MQTT.
        status = self._policy(now)
        if status == "vacation":
            desired_mode, desired_target, reason = "heat", self.away_temperature, "vacation"
        elif status == "paused":
            desired_mode, desired_target, reason = "heat", self.pause_temperature, "paused"
        elif status == "manual" and not (
            self.stop_reason or (self.off_on_report_loss and self.report_problem(now))
        ):
            # The physical button already selected Heat. A saved deadline
            # alone cannot tell us whether the user switched back while HA
            # was down. Leave the valve alone until it reports or time runs out.
            return []
        else:
            desired_mode, desired_target, reason = "auto", None, "weekly schedule"

        # A cancelled request must not trip the protection for the new policy.
        if self.pending_target and self.pending_target.value != desired_target:
            self.pending_target = None
        problem = self.report_problem(now)
        if problem == "mode_unconfirmed" and self.pending_mode.value != desired_mode:
            problem = None
        if self.off_on_report_loss and problem and not self.stop_reason:
            self.stop_reason = problem
        if self.stop_reason:
            self.manual_until = None
            self.pending_target = None
            desired_mode, desired_target, reason = "off", None, "report loss"

        slow = not self.mode_fresh(now) or problem or self.stop_reason
        delay = RETRY if slow else timedelta(seconds=20)
        payload: dict[str, Any] = {}
        # A retry deadline allows another send, but does not prove that the
        # previous command failed. Supersede an outstanding command even if
        # the last observed mode still matches the new policy.
        pending = self.pending_mode
        if pending or desired_mode != self.observed_mode or not self.mode_fresh(now):
            same = pending and pending.value == desired_mode
            if not same or now >= pending.retry_at:
                payload["system_mode"] = desired_mode
                self.pending_mode = Pending(desired_mode, pending.since if same else now, now + delay)
        if desired_target is not None and (
            self.observed_target is None or not self.mode_fresh(now)
            or abs(self.observed_target - desired_target) >= 0.26
        ) and (not self.pending_target or now >= self.pending_target.retry_at):
            since = self.pending_target.since if self.pending_target else now
            payload["occupied_heating_setpoint"] = desired_target
            self.pending_target = Pending(desired_target, since, now + delay)
        return [Command(payload, reason)] if payload else []
