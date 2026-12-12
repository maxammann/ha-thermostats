"""Pure TRVZB weekly schedule validation and encoding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

DAYS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
)
MINIMUM_HEATING_MINUTES = 60
DAY_MINUTES = 24 * 60
WEEK_MINUTES = len(DAYS) * DAY_MINUTES


class ScheduleCapacityError(ValueError):
    """A minimum heating period needs more slots than the valve supports."""


@dataclass(frozen=True)
class Transition:
    minute: int
    temperature: float

    @property
    def time(self) -> str:
        return f"{self.minute // 60:02d}:{self.minute % 60:02d}"


def parse_day(rows: Sequence[Mapping[str, object]]) -> tuple[Transition, ...]:
    """Validate one day against TRVZB's six-transition wire format."""
    if not 1 <= len(rows) <= 6:
        raise ValueError("TRVZB needs 1–6 transitions per day")
    result: list[Transition] = []
    for row in rows:
        at = str(row["at"])
        if len(at) != 5 or at[2] != ":" or not (at[:2] + at[3:]).isdigit():
            raise ValueError(f"Invalid transition time: {at}")
        hour, minute = int(at[:2]), int(at[3:])
        if hour > 23 or minute > 59:
            raise ValueError(f"Invalid transition time: {at}")
        total_minute = hour * 60 + minute
        temperature = float(row["temperature"])
        if not 4 <= temperature <= 35 or temperature * 2 != int(temperature * 2):
            raise ValueError("TRVZB temperatures must be 4–35°C in 0.5°C steps")
        if result and total_minute <= result[-1].minute:
            raise ValueError("Transitions must be strictly increasing")
        result.append(Transition(total_minute, temperature))
    if result[0].minute != 0:
        raise ValueError("The first transition must be at 00:00")
    return tuple(result)


def validate_week(raw: Mapping[str, Sequence[Mapping[str, object]]]) -> dict[str, tuple[Transition, ...]]:
    """Validate the original seven days against the valve's wire format."""
    if set(raw) != set(DAYS):
        raise ValueError("A schedule must define exactly Monday through Sunday")
    return {day: parse_day(raw[day]) for day in DAYS}


def parse_week(raw: Mapping[str, Sequence[Mapping[str, object]]]) -> dict[str, tuple[Transition, ...]]:
    """Protect each scheduled increase for one hour on the cyclic weekly clock."""
    week = validate_week(raw)
    changes = {
        index * DAY_MINUTES + row.minute: row.temperature
        for index, day in enumerate(DAYS)
        for row in week[day]
    }
    previous = week["sunday"][-1].temperature
    rises = {}
    for start, target in changes.items():
        if target > previous:
            rises[start] = target
        previous = target

    # A target can change only at a requested transition or an hour after a
    # rise. Modulo arithmetic also covers a Sunday rise continuing on Monday.
    expiries = {(start + MINIMUM_HEATING_MINUTES) % WEEK_MINUTES for start in rises}
    result: dict[str, list[Transition]] = {day: [] for day in DAYS}
    adjusted = set()
    requested = changes[0]
    for point in sorted(changes.keys() | expiries):
        requested = changes.get(point, requested)
        target = requested
        for start, temperature in rises.items():
            if (point - start) % WEEK_MINUTES < MINIMUM_HEATING_MINUTES:
                target = max(target, temperature)
        index, minute = divmod(point, DAY_MINUTES)
        day = DAYS[index]
        if target != requested:
            adjusted.add(day)
        rows = result[day]
        if not rows or rows[-1].temperature != target:
            rows.append(Transition(minute, target))

    # Keep untouched days byte-for-byte compatible, even redundant YAML slots.
    for day in adjusted:
        if len(result[day]) > 6:
            raise ScheduleCapacityError(
                f"{day}: the one-hour heating minimum needs more than six "
                "transitions. Remove a transition or move the late heating period earlier."
            )
        week[day] = tuple(result[day])
    return week


def encode_day(transitions: Sequence[Transition]) -> str:
    return " ".join(f"{item.time}/{item.temperature:g}" for item in transitions)


def matches_reported_day(transitions: Sequence[Transition], reported: str) -> bool:
    """Zigbee2MQTT pads the TRVZB's six slots by repeating the final slot."""
    expected = encode_day(transitions).split()
    actual = reported.split()
    return actual[:len(expected)] == expected and all(
        slot == expected[-1] for slot in actual[len(expected):]
    )


def serialize_week(week: Mapping[str, Sequence[Transition]]) -> dict[str, list[dict]]:
    """Store and expose the validated schedule in the same shape as YAML."""
    return {
        day: [{"at": item.time, "temperature": item.temperature} for item in week[day]]
        for day in DAYS
    }


def temperature_at(week: Mapping[str, Sequence[Transition]], local_now: datetime) -> float:
    """Find the active target for the status sensor and pause fallback."""
    day = DAYS[local_now.weekday()]
    minute = local_now.hour * 60 + local_now.minute
    return next(
        item.temperature for item in reversed(week[day]) if item.minute <= minute
    )
