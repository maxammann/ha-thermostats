"""Pure mode state machine; Home Assistant and MQTT are only adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any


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
    ) -> None:
        self.manual_duration = timedelta(minutes=manual_minutes)
        self.away_temperature = away_temperature
        self.manual_until = manual_until
        self.observed_mode: str | None = None
        self.observed_target: float | None = None
        self.vacation = False
        self.paused = False
        self.pause_temperature: float | None = None
        self.pending_mode: tuple[str, datetime] | None = None
        self.pending_target: tuple[float, datetime] | None = None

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
                and self.pending_mode is None
                and not (self.vacation or self.paused)
            ):
                self.manual_until = now + self.manual_duration
            if self.pending_mode and self.pending_mode[0] == mode:
                self.pending_mode = None
            self.observed_mode = mode

        raw_target = report.get("occupied_heating_setpoint")
        if raw_target is not None:
            try:
                self.observed_target = float(raw_target)
            except (TypeError, ValueError):
                pass
            if (
                self.pending_target
                and self.observed_target is not None
                and abs(self.observed_target - self.pending_target[0]) < 0.26
            ):
                self.pending_target = None

    def status_reason(self, now: datetime) -> str:
        """Explain the policy selecting the mode, independently of MQTT lag."""
        if self.observed_mode is None:
            return "waiting"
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
        if self.pending_target and now > self.pending_target[1]:
            self.pending_target = None

        # A sleeping valve may not answer the initial state query. Still send
        # the policy mode so an old Heat setting cannot persist indefinitely.
        # Back off while its mode is unknown to avoid flooding Zigbee2MQTT.
        status = self.status_reason(now)
        if status == "waiting":
            if self.vacation:
                status = "vacation"
            elif self.paused:
                status = "paused"
            elif self.manual_until is not None:
                status = "manual"
            else:
                status = "schedule"
        if status == "vacation":
            desired_mode, desired_target, reason = "heat", self.away_temperature, "vacation"
        elif status == "paused":
            desired_mode, desired_target, reason = "heat", self.pause_temperature, "paused"
        elif status == "manual":
            # The physical button already selected Heat. A saved deadline
            # alone cannot tell us whether the user switched back while HA
            # was down. Leave the valve alone until it reports or time runs out.
            return []
        else:
            desired_mode, desired_target, reason = "auto", None, "weekly schedule"

        payload: dict[str, Any] = {}
        # A retry deadline allows another send, but does not prove that the
        # previous command failed. Supersede an outstanding command even if
        # the last observed mode still matches the new policy.
        if self.pending_mode:
            pending, retry_at = self.pending_mode
            send_mode = pending != desired_mode or now >= retry_at
        else:
            send_mode = desired_mode != self.observed_mode
        if send_mode:
            payload["system_mode"] = desired_mode
            retry_delay = timedelta(minutes=5) if self.observed_mode is None else timedelta(seconds=20)
            self.pending_mode = (desired_mode, now + retry_delay)
        if desired_target is not None and (
            self.observed_target is None
            or abs(self.observed_target - desired_target) >= 0.26
        ) and not (
            self.pending_target and abs(self.pending_target[0] - desired_target) < 0.26
        ):
            payload["occupied_heating_setpoint"] = desired_target
            self.pending_target = (desired_target, now + timedelta(seconds=20))
        return [Command(payload, reason)] if payload else []
