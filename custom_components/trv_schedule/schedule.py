"""Pure TRVZB weekly schedule validation and encoding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Mapping, Sequence

DAYS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
)


PLAN_DAYS = (*DAYS, "holiday")


@lru_cache(maxsize=4)
def _easter(year: int) -> date:
    """Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    correction = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * correction) // 451
    month, day = divmod(h + correction - 7 * m + 114, 31)
    return date(year, month, day + 1)


# Statutory holidays: https://im.baden-wuerttemberg.de/de/service/feiertage
_FIXED = {
    (1, 1): "Neujahr",
    (1, 6): "Heilige Drei Könige",
    (5, 1): "Tag der Arbeit",
    (10, 3): "Tag der Deutschen Einheit",
    (11, 1): "Allerheiligen",
    (12, 25): "Erster Weihnachtsfeiertag",
    (12, 26): "Zweiter Weihnachtsfeiertag",
}
_EASTER_OFFSETS = {
    -2: "Karfreitag",
    1: "Ostermontag",
    39: "Christi Himmelfahrt",
    50: "Pfingstmontag",
    60: "Fronleichnam",
}


def holiday_name(local_date: date) -> str | None:
    """Baden-Württemberg public holidays, calculated entirely offline."""
    return _FIXED.get((local_date.month, local_date.day)) or _EASTER_OFFSETS.get(
        (local_date - _easter(local_date.year)).days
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
    """Upgrade seven-day plans with an independently editable Sunday copy."""
    if set(raw) not in (set(DAYS), set(PLAN_DAYS)):
        raise ValueError("Define Monday through Sunday and optionally holiday")
    week = {day: parse_day(raw[day]) for day in DAYS}
    week["holiday"] = parse_day(raw.get("holiday", raw["sunday"]))
    return week


def valve_week(
    week: Mapping[str, tuple[Transition, ...]], today: date
) -> dict[str, tuple[Transition, ...]]:
    """Stage tomorrow before midnight and restore past holidays for next week."""
    result = {day: week[day] for day in DAYS}
    for when in (today, today + timedelta(days=1)):
        if holiday_name(when):
            result[DAYS[when.weekday()]] = week["holiday"]
    return result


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
        for day in PLAN_DAYS
    }


def temperature_at(week: Mapping[str, Sequence[Transition]], local_now: datetime) -> float:
    """Resolve the target in an editor plan or an already projected valve week."""
    day = DAYS[local_now.weekday()]
    if "holiday" in week and holiday_name(local_now.date()):
        day = "holiday"
    minute = local_now.hour * 60 + local_now.minute
    return next(
        item.temperature for item in reversed(week[day]) if item.minute <= minute
    )
