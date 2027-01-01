"""Opt-in recovery for a missed SONOFF time handler at Zigbee2MQTT startup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import TYPE_CHECKING

from homeassistant.components import mqtt, persistent_notification
from homeassistant.helpers.storage import Store

from .schedule import DAYS, matches_reported_day, temperature_at

if TYPE_CHECKING:
    from . import Coordinator, Room


_LOGGER = logging.getLogger(__name__)
COOLDOWN = timedelta(days=1)
READ_WINDOW = timedelta(minutes=2)


class ClockRecovery:
    """Only a live unsupported → recognized transition can arm recovery."""

    def __init__(self, coordinator: Coordinator) -> None:
        self._coordinator = coordinator
        self._store = Store(coordinator.hass, 1, "trv_schedule.clock_recovery")
        self._blocked_until = datetime.max.replace(tzinfo=timezone.utc)
        self._probes: dict[str, datetime] = {}
        self._updating: set[str] = set()
        self._missing: dict[str, str] = {}
        self._first = self._ready = False

    async def load(self) -> None:
        try:
            data = await self._store.async_load()
            if data is None:
                self._blocked_until = datetime.min.replace(tzinfo=timezone.utc)
            else:
                until = datetime.fromisoformat(data["blocked_until"])
                if until.tzinfo is None:
                    raise ValueError("Missing UTC offset")
                self._blocked_until = until
        except Exception:
            _LOGGER.exception("Cannot load restart cooldown. Automatic recovery disabled")

    def bridge_state(self, live_online: bool) -> None:
        self._first = live_online
        self._ready = False
        self._missing.clear()
        self._probes.clear()

    def observe_update(self, room: Room, state: object) -> None:
        if state in ("updating", "scheduled"):
            self._updating.add(room.name)
        elif state in ("idle", "available"):
            self._updating.discard(room.name)

    def inventory(self, devices: list) -> None:
        """Only consider the first live device list after a live online message."""
        devices_by_name = {
            item["friendly_name"]: item for item in devices
            if isinstance(item, dict) and isinstance(item.get("friendly_name"), str)
        }
        names = {room.friendly_name for room in self._coordinator.rooms.values()}
        if self._first:
            self._first = False
            for name in names:
                item = devices_by_name.get(name, {})
                address = item.get("ieee_address")
                if item.get("supported") is False and isinstance(address, str) and address:
                    self._missing[name] = address

        self._ready = bool(self._missing) and all(
            (item := devices_by_name.get(name))
            and item.get("supported") is True
            and item.get("model_id") == "TRVZB"
            and item.get("interview_state") == "SUCCESSFUL"
            and not item.get("disabled")
            and (name not in self._missing or item.get("ieee_address") == self._missing[name])
            for name in names
        )
        if not self._ready:
            self._probes.clear()

    def _eligible(self, room: Room, now: datetime) -> bool:
        c = self._coordinator
        warning = room.verification.warning
        if (
            not self._ready or self._updating or room.friendly_name not in self._missing
            or room.bridge_issue != "late_interview" or warning is None
            or room.controller.observed_mode != "auto" or room.controller.pending_mode
            or room.controller.observed_target != warning.reported
            or room.controller.status_reason(now) != "schedule"
            or any(r.bridge_issue not in (None, "late_interview") for r in c.rooms.values())
            or any(state.attributes.get("in_progress") for state in c.hass.states.async_all("update"))
        ):
            return False
        # 2000-01-01 minus 1970-01-01 is 10,957 days, or two days modulo seven.
        local = now.astimezone(c.local_zone)
        shifted = local - timedelta(days=2)
        return (
            temperature_at(room.week, local) == warning.scheduled
            and temperature_at(room.week, shifted) == warning.reported
            and all(
                matches_reported_day(room.week[day], room.reported_schedules.get(day, ""))
                for day in (DAYS[local.weekday()], DAYS[shifted.weekday()])
            )
        )

    async def check(self, room: Room, now: datetime) -> None:
        c = self._coordinator
        if now < self._blocked_until or not self._eligible(room, now):
            self._probes.pop(room.name, None)
            return
        probe = self._probes.get(room.name)
        if probe is None:
            self._probes[room.name] = now
            await c._publish(
                room, {"system_mode": "", "occupied_heating_setpoint": ""},
                "confirm suspected weekday offset", suffix="get",
            )
            return
        confirmed = room.verification.confirmed_at
        if not confirmed or not probe < confirmed <= now or now - probe > READ_WINDOW:
            return

        # Reserve the one bridge-wide attempt before yielding to other rooms.
        self._blocked_until = now + COOLDOWN
        try:
            await self._store.async_save({"blocked_until": self._blocked_until.isoformat()})
            # A mode change may still be queued behind the room lock during I/O.
            current = datetime.now(timezone.utc)
            if (
                self._probes.get(room.name) != probe
                or not confirmed <= current <= probe + READ_WINDOW
                or not self._eligible(room, current)
                or any(
                    helper and (state := c.hass.states.get(helper)) and state.state == "on"
                    for helper in (c.global_vacation, room.local_vacation, c.pause)
                )
            ):
                return
            self.bridge_state(False)
            # A restart is not idempotent. Never retain or redeliver the request.
            await mqtt.async_publish(
                c.hass, f"{c.prefix}/bridge/request/restart", "", qos=0, retain=False,
            )
        except Exception:
            _LOGGER.exception("Could not request Zigbee2MQTT recovery for %s", room.name)
            return
        persistent_notification.async_create(
            c.hass,
            f"{room.name}: Das Ventil folgt vermutlich dem Zeitplan von vorgestern. "
            "Ein Neustart von Zigbee2MQTT wurde angefordert. Das Ventil fragt die Uhrzeit "
            "selbst ab. Bitte den Sollwert nach der nächsten Zeitsynchronisation prüfen.",
            title="Zigbee2MQTT – Zeitkorrektur angefordert",
            notification_id="trv_schedule_clock_recovery",
        )
