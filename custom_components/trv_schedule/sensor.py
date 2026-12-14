"""Read-only explanation of each room's current control policy."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from . import DOMAIN
from .schedule import temperature_at

if TYPE_CHECKING:
    from . import Coordinator, Room


REASON_LABELS = {
    "waiting": "Warte auf Ventil",
    "stopped": "Schutzstopp",
    "schedule": "Zeitplan",
    "manual": "Manuell",
    "vacation": "Urlaub",
    "paused": "Pausiert",
    "mismatch": "Zeitplanabweichung",
}
REASON_ICONS = {
    "waiting": "mdi:help-circle-outline",
    "stopped": "mdi:alert-octagon-outline",
    "schedule": "mdi:calendar-clock",
    "manual": "mdi:hand-back-right",
    "vacation": "mdi:beach",
    "paused": "mdi:pause-circle",
    "mismatch": "mdi:calendar-alert",
}


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Load one reason sensor for every configured radiator."""
    if discovery_info is None:
        return
    coordinator: Coordinator = hass.data[DOMAIN]
    async_add_entities(
        [ControlReasonSensor(coordinator, room) for room in coordinator.rooms.values()]
    )


class ControlReasonSensor(SensorEntity):
    """Show why the controller selects Auto or Heat for a radiator."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(REASON_LABELS.values())

    def __init__(self, coordinator: Coordinator, room: Room) -> None:
        self._coordinator = coordinator
        self._room = room
        self._attr_name = f"{room.name} Heizsteuerung"
        self._attr_unique_id = f"{room.friendly_name}_control_reason"
        self._snapshot = self._build_snapshot()

    @property
    def native_value(self) -> str:
        return self._snapshot[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._snapshot[1]

    @property
    def icon(self) -> str:
        return REASON_ICONS[self._snapshot[2]]

    def _build_snapshot(self) -> tuple[str, dict[str, Any], str]:
        now = datetime.now(timezone.utc)
        reason = self._room.controller.status_reason(now)
        local_now = now.astimezone(self._coordinator.local_zone)
        global_vacation = self._is_on(self._coordinator.global_vacation)
        local_vacation = self._is_on(self._room.local_vacation)
        sources = []
        if global_vacation:
            sources.append("global")
        if local_vacation:
            sources.append("room")
        attrs: dict[str, Any] = {
            "valve_mode": (
                self._room.controller.observed_mode if self._room.controller.mode_fresh(now) else None
            ),
            "requested_mode": (
                {"waiting": None, "stopped": "off", "schedule": "auto"}.get(reason, "heat")
            ),
            "scheduled_temperature": temperature_at(self._room.week, local_now),
            "preferred_temperature_source": (
                self._room.room_sensor
                if self._room.room_sensor and not self._room.sensor_was_local
                else "local"
            ),
            "dry_run": self._coordinator.dry_run,
        }
        if reason in ("waiting", "stopped"):
            controller = self._room.controller
            attrs["report_problem"] = controller.stop_reason or controller.report_problem(now)
            if controller.last_mode_report:
                attrs["last_mode_report"] = controller.last_mode_report.isoformat()
        if sources:
            attrs["vacation_source"] = ", ".join(sources)
        if self._room.bridge_issue:
            attrs["bridge_startup_issue"] = self._room.bridge_issue
        if reason == "manual" and self._room.controller.manual_until is not None:
            attrs["manual_until"] = self._room.controller.manual_until.isoformat()
        warning = self._room.verification.warning
        if reason == "schedule" and warning:
            reason = "mismatch"
            attrs["reported_target"] = warning.reported
            attrs["matching_weekdays"] = list(warning.matching_days)
        return REASON_LABELS[reason], attrs, reason

    def _is_on(self, entity_id: str | None) -> bool:
        state = self._coordinator.hass.states.get(entity_id) if entity_id else None
        return state is not None and state.state == "on"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.subscribe(self._room.name, self._handle_update)
        )
        self._handle_update()

    @callback
    def _handle_update(self) -> None:
        snapshot = self._build_snapshot()
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            self.async_write_ha_state()
