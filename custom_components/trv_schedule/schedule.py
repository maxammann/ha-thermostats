"""Pure TRVZB weekly schedule validation and encoding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

DAYS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
)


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


def parse_week(raw: Mapping[str, Sequence[Mapping[str, object]]]) -> dict[str, tuple[Transition, ...]]:
    """Require all seven days so the valve never runs a stale schedule."""
    if set(raw) != set(DAYS):
        raise ValueError("A schedule must define exactly Monday through Sunday")
    return {day: parse_day(raw[day]) for day in DAYS}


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
    """Find the active target; used only when pause needs a fallback target."""
    day = DAYS[local_now.weekday()]
    minute = local_now.hour * 60 + local_now.minute
    return next(
        item.temperature for item in reversed(week[day]) if item.minute <= minute
    )
