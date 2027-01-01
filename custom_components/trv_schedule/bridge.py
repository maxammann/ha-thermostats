"""Watch Zigbee2MQTT device recognition and forward live startup evidence."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.core import callback

if TYPE_CHECKING:
    from . import Coordinator, Room


MESSAGES = {
    "unsupported": "Zigbee2MQTT erkennt das Ventil nicht als unterstütztes Gerät.",
    "interview_failed": "Die Geräteabfrage in Zigbee2MQTT ist fehlgeschlagen.",
    "interview_pending": "Zigbee2MQTT hat die Geräteabfrage noch nicht abgeschlossen.",
    "late_interview": (
        "Zigbee2MQTT hat die Geräteabfrage erst im laufenden Betrieb abgeschlossen. "
        "Möglicherweise wurde die Zeitkorrektur für das Ventil beim Start übersprungen."
    ),
}


class BridgeMonitor:
    """Keep warnings until a new online announcement and healthy inventory."""

    def __init__(self, coordinator: Coordinator) -> None:
        self._coordinator = coordinator
        self._rooms = {room.friendly_name: room for room in coordinator.rooms.values()}
        self._offline = False
        self._awaiting_inventory: set[str] = set()

    @callback
    def receive(self, message) -> None:
        topic = message.topic.rsplit("/", 1)[-1]
        try:
            data = json.loads(message.payload)
        except (ValueError, TypeError):
            if topic != "state" or message.payload not in ("online", "offline"):
                return
            data = message.payload

        if topic == "state":
            state = data.get("state") if isinstance(data, dict) else data
            if state in ("online", "offline"):
                self._offline = state == "offline"
                self._coordinator.repairs.watch("bridge_offline", None, self._offline)
                if self._coordinator.clock_recovery:
                    self._coordinator.clock_recovery.bridge_state(not self._offline and not message.retain)
                # Retained state is also delivered when only HA reconnects.
                if self._offline:
                    self._awaiting_inventory.clear()
                elif not message.retain:
                    self._awaiting_inventory = set(self._rooms)
            return
        if self._offline:
            return
        if topic == "devices" and isinstance(data, list):
            self._inventory(data, message.retain)
            if self._coordinator.clock_recovery and not message.retain:
                self._coordinator.clock_recovery.inventory(data)
        elif topic == "event" and not message.retain and isinstance(data, dict):
            if data.get("type") == "device_interview" and isinstance(data.get("data"), dict):
                self._interview(data["data"])

    def _inventory(self, devices: list, retained: bool) -> None:
        for item in devices:
            if not isinstance(item, dict) or not isinstance(item.get("friendly_name"), str):
                continue
            name = item["friendly_name"]
            room = self._rooms.get(name)
            if room is None or (retained and name in self._awaiting_inventory):
                continue
            state = item.get("interview_state")
            if item.get("supported") is False:
                self._set(room, "unsupported")
            elif state == "FAILED":
                self._set(room, "interview_failed")
            elif state in ("PENDING", "IN_PROGRESS") or item.get("interview_completed") is False:
                self._set(room, "interview_pending")
            elif item.get("supported") is True and (
                state == "SUCCESSFUL" or item.get("interview_completed") is True
            ):
                if name in self._awaiting_inventory:
                    self._set(room, None)
                elif room.bridge_issue:
                    # The device list is normally published before bridge/event.
                    self._set(room, "late_interview")
            else:
                continue
            self._awaiting_inventory.discard(name)

    def _interview(self, data: dict) -> None:
        name = data.get("friendly_name")
        room = self._rooms.get(name) if isinstance(name, str) else None
        if room is None:
            return
        if data.get("status") == "failed":
            self._set(room, "interview_failed")
        elif data.get("status") == "successful":
            self._set(room, "unsupported" if data.get("supported") is False else "late_interview")
        else:
            return
        self._awaiting_inventory.discard(name)

    def _set(self, room: Room, issue: str | None) -> None:
        if issue == room.bridge_issue:
            return
        room.bridge_issue = issue
        key = f"trv_schedule_bridge_{room.name}"
        if issue:
            self._coordinator.repairs.report("bridge", room.name, translation=f"bridge_{issue}")
            persistent_notification.async_create(
                self._coordinator.hass,
                f"{MESSAGES[issue]} Bitte Geräteerkennung und aktiven Sollwert prüfen. "
                "Bei abweichendem Wochentag Zigbee2MQTT nach erfolgreicher Geräteerkennung neu starten.",
                title=f"{room.name} – Zigbee2MQTT prüfen",
                notification_id=key,
            )
        else:
            self._coordinator.repairs.clear("bridge", room.name)
            persistent_notification.async_dismiss(self._coordinator.hass, key)
        self._coordinator._notify(room)
