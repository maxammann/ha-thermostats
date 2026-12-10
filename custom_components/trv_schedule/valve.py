"""Validate and encode the SONOFF TRVZB's temperature control settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class ValveLimits:
    minimum_open_percent: int = 0
    maximum_open_percent: int = 100

    @classmethod
    def from_config(cls, raw: Mapping[str, object] | None) -> ValveLimits:
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError("valve_limits must be a mapping")
        unknown = set(raw) - {"minimum_open_percent", "maximum_open_percent"}
        if unknown:
            raise ValueError(f"Unknown valve_limits options: {sorted(unknown)}")
        minimum = raw.get("minimum_open_percent", 0)
        maximum = raw.get("maximum_open_percent", 100)
        for label, value in (("minimum_open_percent", minimum), ("maximum_open_percent", maximum)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
                raise ValueError(f"{label} must be an integer from 0 to 100")
        if minimum > maximum:
            raise ValueError("minimum_open_percent cannot exceed maximum_open_percent")
        return cls(minimum, maximum)

    def mqtt_payload(self) -> dict[str, int]:
        # A closing degree of 100 closes completely; 90 leaves about 10% open.
        return {
            "valve_opening_degree": self.maximum_open_percent,
            "valve_closing_degree": 100 - self.minimum_open_percent,
        }


@dataclass(frozen=True)
class ValveSettings:
    smart_adaptive: bool
    limits: ValveLimits

    @classmethod
    def from_config(
        cls, raw: Mapping[str, object], room: Mapping[str, object] | None = None
    ) -> ValveSettings:
        adaptive = (room or {}).get("smart_adaptive", raw.get("smart_adaptive", False))
        if not isinstance(adaptive, bool):
            raise ValueError("smart_adaptive must be true or false")
        limits = ValveLimits.from_config(raw.get("valve_limits"))
        if adaptive and limits != ValveLimits():
            raise ValueError("smart_adaptive cannot be combined with nondefault valve_limits")
        return cls(adaptive, limits)

    def mqtt_payloads(self) -> tuple[dict[str, bool | int], ...]:
        if self.smart_adaptive:
            return ({"smart_temperature_control": True},)
        return ({"smart_temperature_control": False}, self.limits.mqtt_payload())
