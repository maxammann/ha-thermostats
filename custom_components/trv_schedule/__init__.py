"""Prototype TRVZB native schedule integration for Home Assistant.

No climate entity is created: Zigbee2MQTT already exposes one. This integration
is the single writer for native weekly schedules and physical mode overrides.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from collections.abc import Callable
from zoneinfo import ZoneInfo

import voluptuous as vol

from homeassistant.components import mqtt, persistent_notification
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.discovery import async_load_platform
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store

from .bridge import BridgeMonitor
from .controller import RoomController
from .issues import DOMAIN, Repairs
from .schedule import DAYS, encode_day, matches_reported_day, parse_week, serialize_week, temperature_at
from .valve import ValveLimits
from .verification import ScheduleCheck
from .panel import async_register as async_register_panel

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = vol.Schema({vol.Optional(DOMAIN): dict}, extra=vol.ALLOW_EXTRA)


def _is_on(hass: HomeAssistant, entity_id: str | None) -> bool:
    state = hass.states.get(entity_id) if entity_id else None
    return state is not None and state.state == "on"


class Room:
    def __init__(self, raw: dict, manual_minutes: int, saved_until: str | None) -> None:
        self.name = str(raw["name"])
        self.friendly_name = str(raw["friendly_name"])
        self.bridge_issue: str | None = None
        self.room_sensor = raw.get("room_sensor")
        self.local_vacation = raw.get("local_vacation")
        self.week = parse_week(raw["schedule"])
        self.away_temperature = float(raw.get("away_temperature", 16))
        if self.away_temperature * 2 != int(self.away_temperature * 2):
            raise ValueError(f"{self.name}: away_temperature needs 0.5°C steps")
        if not 4 <= self.away_temperature <= 35:
            raise ValueError(f"{self.name}: away_temperature outside TRVZB range")
        deadline = datetime.fromisoformat(saved_until) if saved_until else None
        if deadline is not None and deadline.tzinfo is None:
            raise ValueError("Stored manual deadline must be timezone aware")
        self.controller = RoomController(
            manual_minutes=manual_minutes,
            away_temperature=self.away_temperature,
            manual_until=deadline,
        )
        self.lock = asyncio.Lock()
        self.last_sensor_value: float | None = None
        self.sensor_was_local = False
        self.smart_control_warned = False
        self.verification = ScheduleCheck()
        self.reported_schedules: dict[str, str] = {}
        self.next_schedule_retry: datetime | None = None


class Coordinator:
    def __init__(self, hass: HomeAssistant, raw: dict) -> None:
        self.hass = hass
        self.repairs = Repairs(hass)
        self.dry_run = bool(raw.get("dry_run", True))
        self.off_on_report_loss = raw.get("off_on_report_loss", False)
        if not isinstance(self.off_on_report_loss, bool):
            raise ValueError("off_on_report_loss must be a boolean")
        self.stop_store = Store(hass, 1, f"{DOMAIN}.report_loss_stops")
        self._stops: dict[str, str] = {}
        self._next_query: dict[str, datetime] = {}
        self.prefix = str(raw.get("mqtt_prefix", "zigbee2mqtt")).rstrip("/")
        self.global_vacation = raw.get("global_vacation")
        self.pause = raw.get("pause")
        self.manual_minutes = int(raw.get("manual_minutes", RoomController.DEFAULT_MANUAL_MINUTES))
        if self.manual_minutes < 1:
            raise ValueError("manual_minutes must be positive")
        self.valve_limits = ValveLimits.from_config(raw.get("valve_limits"))
        self.raw_rooms = raw["rooms"]
        self.rooms: dict[str, Room] = {}
        self._listeners: dict[str, set[Callable[[], None]]] = {}
        self.store = Store(hass, 1, f"{DOMAIN}.manual_deadlines")
        self.schedule_store = Store(hass, 1, f"{DOMAIN}.weekly_schedules")
        self._schedule_overrides: dict[str, dict] = {}
        self._schedule_lock = asyncio.Lock()
        self._last_saved: dict[str, str] = {}
        self._store_lock = asyncio.Lock()
        self._unsubs: list = []
        self.local_zone = ZoneInfo(hass.config.time_zone)

    async def start(self) -> None:
        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            raise RuntimeError("The HA MQTT integration is unavailable")
        saved = await self.store.async_load() or {}
        self._stops = await self.stop_store.async_load() or {}
        if not self.off_on_report_loss and self._stops:
            self._stops = {}
            if not self.dry_run:
                await self.stop_store.async_save({})
        stored_overrides = await self.schedule_store.async_load() or {}
        self._schedule_overrides = dict(stored_overrides) if isinstance(stored_overrides, dict) else {}
        cleaned_overrides = not isinstance(stored_overrides, dict)
        self._last_saved = dict(saved)
        for raw in self.raw_rooms:
            room = Room(raw, self.manual_minutes, saved.get(str(raw["name"])))
            if room.name in self._schedule_overrides:
                try:
                    room.week = parse_week(self._schedule_overrides[room.name])
                except (ValueError, KeyError, TypeError, AttributeError) as err:
                    _LOGGER.warning("Ignoring invalid saved schedule for %s: %s", room.name, err)
                    self.repairs.report("invalid_schedule", room.name)
                    self._schedule_overrides.pop(room.name)
                    cleaned_overrides = True
            if room.name in self.rooms:
                raise ValueError(f"Duplicate room name: {room.name}")
            room.controller.off_on_report_loss = self.off_on_report_loss
            room.controller.stop_reason = self._stops.get(room.name)
            if room.controller.stop_reason:
                room.controller.manual_until = None
            if any(other.friendly_name == room.friendly_name for other in self.rooms.values()):
                raise ValueError(f"Duplicate Zigbee2MQTT friendly name: {room.friendly_name}")
            self.rooms[room.name] = room
        if cleaned_overrides:
            await self.schedule_store.async_save(self._schedule_overrides)

        bridge = BridgeMonitor(self)
        for topic in ("state", "event", "devices"):
            self._unsubs.append(
                await mqtt.async_subscribe(
                    self.hass, f"{self.prefix}/bridge/{topic}", bridge.receive, qos=0,
                )
            )
        for room in self.rooms.values():
            self._unsubs.append(
                await mqtt.async_subscribe(
                    self.hass,
                    f"{self.prefix}/{room.friendly_name}",
                    self._message_handler(room),
                    qos=0,
                )
            )
        self._unsubs.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._timer, timedelta(seconds=30))
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._refresh_room_sensors, timedelta(minutes=30)
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)
        )
        for room in self.rooms.values():
            if room.controller.stop_reason:
                await self._locked_reconcile(room)
            await self._write_limits(room)
            await self._write_schedule(room)
            room.next_schedule_retry = datetime.now(timezone.utc) + timedelta(minutes=5)
            await self._mirror_sensor(room, force=True)
            if not room.controller.stop_reason:
                await self._query(room, datetime.now(timezone.utc))
        _LOGGER.info("TRV schedule prototype started (%s rooms, dry_run=%s)", len(self.rooms), self.dry_run)

    async def _query(self, room: Room, now: datetime) -> None:
        if room.name in self._next_query and now < self._next_query[room.name]:
            return
        self._next_query[room.name] = now + timedelta(minutes=5)
        await self._publish(
            room, {"system_mode": "", "occupied_heating_setpoint": ""},
            "valve state query", suffix="get",
        )

    def _message_handler(self, room: Room):
        @callback
        def received(message) -> None:
            # A broker replay is no evidence of a new button press or of an
            # override ending. Startup requests the current mode explicitly.
            if message.retain:
                return
            received_at = datetime.now(timezone.utc)
            try:
                payload = json.loads(message.payload)
            except (TypeError, ValueError):
                _LOGGER.warning("Ignoring invalid MQTT state for %s", room.name)
                return
            if not isinstance(payload, dict):
                return
            self.hass.async_create_task(self._handle_report(room, payload, received_at))

        return received

    async def _publish(
        self, room: Room, payload: dict, reason: str, *, suffix: str = "set"
    ) -> None:
        topic = f"{self.prefix}/{room.friendly_name}/{suffix}"
        if self.dry_run and suffix != "get":
            _LOGGER.info("DRY RUN %s %s: %s (%s)", room.name, topic, payload, reason)
            return
        with self.repairs.track_io("mqtt_publish", room.name):
            await mqtt.async_publish(
                self.hass, topic, json.dumps(payload), qos=1, retain=False
            )
        _LOGGER.info("Sent %s: %s (%s)", room.name, payload, reason)

    async def _write_limits(self, room: Room) -> None:
        await self._publish(
            room, self.valve_limits.mqtt_payload(), "global valve limits"
        )

    async def _write_schedule(self, room: Room, days=DAYS) -> None:
        # Z2M documents these fields as write-only; send every day at startup.
        for day in days:
            await self._publish(
                room,
                {f"weekly_schedule_{day}": encode_day(room.week[day])},
                "weekly schedule",
            )

    def schedule_data(self) -> dict:
        """Return editable schedules without exposing MQTT names or entity IDs."""
        return {
            "dry_run": self.dry_run,
            "rooms": [
                {
                    "name": room.name,
                    "label": room.name.replace("_", " ").title(),
                    "source": "editor" if room.name in self._schedule_overrides else "yaml",
                    "week": serialize_week(room.week),
                }
                for room in self.rooms.values()
            ],
        }

    async def set_schedule(self, name: str, raw_week: dict | None) -> None:
        """Persist a UI override, then send all seven valve days."""
        room = self.rooms[name]
        if raw_week is None:
            source = next(raw for raw in self.raw_rooms if str(raw["name"]) == name)
            week = parse_week(source["schedule"])
        else:
            week = parse_week(raw_week)
        async with self._schedule_lock, room.lock:
            overrides = dict(self._schedule_overrides)
            if raw_week is None:
                overrides.pop(name, None)
            else:
                overrides[name] = serialize_week(week)
            with self.repairs.track_io("schedule_save"):
                await self.schedule_store.async_save(overrides)
            self._schedule_overrides = overrides
            room.week = week
            self.repairs.clear("invalid_schedule", name)
            await self._write_schedule(room)
            room.next_schedule_retry = datetime.now(timezone.utc) + timedelta(minutes=5)
            await self._reconcile(room)

    async def _repair_schedule(self, room: Room) -> None:
        """Retry one unconfirmed valve day at a time without flooding Zigbee."""
        now = datetime.now(timezone.utc)
        stale = next(
            (
                day for day in DAYS
                if day in room.reported_schedules
                and not matches_reported_day(room.week[day], room.reported_schedules[day])
            ),
            None,
        )
        self.repairs.watch("stale_schedule", room.name, not self.dry_run and stale is not None)
        if stale is None or (room.next_schedule_retry is not None and now < room.next_schedule_retry):
            return
        await self._write_schedule(room, days=(stale,))
        room.next_schedule_retry = now + timedelta(minutes=5)
        _LOGGER.warning("%s: retrying stale %s valve schedule", room.name, stale)

    async def _reconcile(self, room: Room) -> None:
        await self._apply_policy(room)
        now = datetime.now(timezone.utc)
        check = room.verification
        previous = check.warning
        enabled = (
            room.controller.status_reason(now) == "schedule"
            and room.controller.observed_mode == "auto"
            and room.controller.pending_mode is None
        )
        if check.check(room.week, now, now.astimezone(self.local_zone), enabled):
            await self._publish(
                room, {"system_mode": "", "occupied_heating_setpoint": ""},
                "verify active schedule", suffix="get",
            )
        if previous != check.warning:
            notification_id = f"{DOMAIN}_schedule_{room.name}"
            if check.warning:
                self.repairs.report(
                    "schedule_mismatch", room.name,
                    reported=f"{check.warning.reported:g}", scheduled=f"{check.warning.scheduled:g}",
                )
                persistent_notification.async_create(
                    self.hass, check.warning.message(),
                    title=f"{room.name} – Zeitplanabweichung", notification_id=notification_id,
                )
            else:
                self.repairs.clear("schedule_mismatch", room.name)
                persistent_notification.async_dismiss(self.hass, notification_id)
            self._notify(room)

    async def _apply_policy(self, room: Room) -> None:
        now = datetime.now(timezone.utc)
        local_now = now.astimezone(self.local_zone)
        before = room.controller.manual_until
        room.controller.set_flags(
            vacation=_is_on(self.hass, self.global_vacation)
            or _is_on(self.hass, room.local_vacation),
            paused=_is_on(self.hass, self.pause),
            fallback_temperature=temperature_at(room.week, local_now),
        )
        commands = room.controller.reconcile(now)
        self.repairs.watch(
            "mode_unconfirmed", room.name,
            room.controller.observed_mode is None
            or (not self.dry_run and room.controller.pending_mode is not None),
        )
        self._notify(room)
        try:
            if room.controller.stop_reason and room.name not in self._stops:
                _LOGGER.warning(
                    "%s: requesting Off after %s (dry_run=%s)",
                    room.name, room.controller.stop_reason, self.dry_run,
                )
                await self._store_stop(room, room.controller.stop_reason)
            if before != room.controller.manual_until:
                await self._save_deadlines()
        finally:
            # A local disk failure must not block a protective Off request.
            for command in commands:
                await self._publish(room, command.payload, command.reason)
        if room.controller.stop_reason or room.controller.report_problem(now):
            await self._query(room, now)

    async def _store_stop(self, room: Room, reason: str | None) -> None:
        async with self._store_lock:
            stops = dict(self._stops)
            if reason:
                stops[room.name] = reason
            else:
                stops.pop(room.name, None)
            if not self.dry_run:
                await self.stop_store.async_save(stops)
            self._stops = stops

    async def resume(self, call) -> None:
        """Only an explicit operator decision may end a protective stop."""
        room = self.rooms[call.data["room"]]
        async with room.lock:
            controller = room.controller
            if not controller.stop_reason:
                raise ServiceValidationError("This room has no report-loss stop.")
            if (
                controller.last_mode_report is None
                or datetime.now(timezone.utc) - controller.last_mode_report >= timedelta(minutes=5)
            ):
                raise ServiceValidationError("Wait for a recent valve mode report before resuming.")
            await self._store_stop(room, None)
            controller.stop_reason = None
            # Supersede any outstanding Off request, including a delayed one.
            await self._reconcile(room)

    async def _handle_report(
        self, room: Room, payload: dict, received_at: datetime
    ) -> None:
        async with room.lock:
            if payload.get("smart_temperature_control") is True:
                if not room.smart_control_warned:
                    _LOGGER.warning(
                        "%s has smart temperature control enabled; Zigbee2MQTT may ignore the valve opening limit",
                        room.name,
                    )
                    room.smart_control_warned = True
                    if not self.dry_run and self.valve_limits.maximum_open_percent < 100:
                        self.repairs.report("opening_limit", room.name)
            elif payload.get("smart_temperature_control") is False:
                room.smart_control_warned = False
                self.repairs.clear("opening_limit", room.name)
            room.verification.observe(payload, received_at)
            before = room.controller.manual_until
            room.controller.observe(payload, received_at)
            for day in DAYS:
                reported = payload.get(f"weekly_schedule_{day}")
                if isinstance(reported, str):
                    room.reported_schedules[day] = reported
            if before != room.controller.manual_until:
                if room.controller.manual_until is not None:
                    _LOGGER.info(
                        "%s entered manual mode until %s",
                        room.name,
                        room.controller.manual_until.isoformat(),
                    )
                else:
                    _LOGGER.info("%s returned to scheduled mode", room.name)
                await self._save_deadlines()
            await self._reconcile(room)
            await self._repair_schedule(room)

    async def _save_deadlines(self) -> None:
        if self.dry_run:
            return
        saved = {
            room.name: room.controller.manual_until.isoformat()
            for room in self.rooms.values()
            if room.controller.manual_until is not None
        }
        async with self._store_lock:
            if saved != self._last_saved:
                with self.repairs.track_io("deadline_save"):
                    await self.store.async_save(saved)
                self._last_saved = saved

    async def _mirror_sensor(self, room: Room, *, force: bool = False) -> None:
        if not room.room_sensor:
            return
        state = self.hass.states.get(room.room_sensor)
        try:
            value = round(float(state.state), 1) if state else None
            if value is not None and not 0 <= value <= 99.9:
                value = None
        except (TypeError, ValueError):
            value = None
        self.repairs.watch("room_sensor", room.name, value is None)
        if value is None:
            if not room.sensor_was_local:
                await self._publish(
                    room,
                    {"temperature_sensor_select": "local_temperature"},
                    "room sensor unavailable",
                )
                room.sensor_was_local = True
            self._notify(room)
            return
        if force or room.sensor_was_local or room.last_sensor_value != value:
            await self._publish(
                room,
                {
                    "external_temperature_input": value,
                    "temperature_sensor_select": "remote_temperature",
                },
                "room sensor update",
            )
            room.last_sensor_value = value
            room.sensor_was_local = False
            self._notify(room)

    @callback
    def subscribe(self, room_name: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self._listeners.setdefault(room_name, set())
        listeners.add(listener)
        return lambda: listeners.discard(listener)

    @callback
    def _notify(self, room: Room) -> None:
        for listener in self._listeners.get(room.name, ()):
            listener()

    @callback
    def _state_changed(self, event) -> None:
        entity_id = event.data.get("entity_id")
        relevant = {self.global_vacation, self.pause}
        for room in self.rooms.values():
            if entity_id == room.room_sensor:
                self.hass.async_create_task(self._mirror_sensor(room))
            if entity_id == room.local_vacation or entity_id in relevant:
                self.hass.async_create_task(self._locked_reconcile(room))

    async def _locked_reconcile(self, room: Room) -> None:
        async with room.lock:
            await self._reconcile(room)
            await self._repair_schedule(room)

    @callback
    def _timer(self, now: datetime) -> None:
        for room in self.rooms.values():
            self.hass.async_create_task(self._locked_reconcile(room))

    @callback
    def _refresh_room_sensors(self, now: datetime) -> None:
        # TRVZB falls back to local sensing after about two hours of silence.
        for room in self.rooms.values():
            self.hass.async_create_task(self._mirror_sensor(room, force=True))

    @callback
    def _stop(self, event) -> None:
        self.stop()

    def stop(self, *, failed_setup: bool = False) -> None:
        self.repairs.stop(failed_setup=failed_setup)
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._listeners.clear()


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN not in config:
        return True
    coordinator = None
    try:
        coordinator = Coordinator(hass, config[DOMAIN])
        await coordinator.start()
    except Exception as err:
        if coordinator is not None:
            coordinator.stop(failed_setup=True)
        ir.async_create_issue(
            hass, DOMAIN, "setup_failed", is_fixable=False,
            severity=ir.IssueSeverity.ERROR, translation_key="setup_failed",
        )
        if not isinstance(err, (RuntimeError, ValueError, KeyError)):
            raise
        _LOGGER.error("Could not start TRV schedule prototype: %s", err)
        return False
    ir.async_delete_issue(hass, DOMAIN, "setup_failed")
    hass.data[DOMAIN] = coordinator
    async_register_admin_service(
        hass, DOMAIN, "resume", coordinator.resume,
        schema=vol.Schema({vol.Required("room"): vol.In(list(coordinator.rooms))}),
    )
    await async_register_panel(hass)
    hass.async_create_task(
        hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data={})
    )
    hass.async_create_task(
        async_load_platform(hass, Platform.SENSOR, DOMAIN, config[DOMAIN], config)
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """The YAML-backed entry exposes this integration's configuration panel."""
    return DOMAIN in hass.data
