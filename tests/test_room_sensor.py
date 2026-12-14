"""Verify the temperature and source actually published to Zigbee2MQTT."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from test_override_mqtt import load_integration


class RoomSensorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        trv = load_integration()
        self.state = SimpleNamespace(state="20", attributes={"unit_of_measurement": "°C"})
        self.state.last_reported = datetime.now(timezone.utc)
        self.tasks = []
        hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="UTC"), states={"sensor.room": self.state},
            async_create_task=self.tasks.append,
        )
        raw = {
            "name": "Room", "friendly_name": "TRV", "room_sensor": "sensor.room",
            "schedule": {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS},
        }
        self.coordinator = trv.Coordinator(hass, {"rooms": [raw]})
        self.room = trv.Room(raw, 60, None)
        self.coordinator.rooms[self.room.name] = self.room
        self.publish = self.coordinator._publish = AsyncMock()

    async def test_periodic_refresh_retries_local_and_recovery_resends_same_value(self):
        await self.coordinator._mirror_sensor(self.room)
        self.state.state = "unavailable"
        await self.coordinator._mirror_sensor(self.room)
        await self.coordinator._mirror_sensor(self.room)
        self.coordinator._refresh_room_sensors(None)
        await self.tasks.pop()
        self.state.state = "20"
        await self.coordinator._mirror_sensor(self.room)
        local = {"temperature_sensor_select": "local_temperature"}
        remote = {"temperature_sensor_select": "remote_temperature", "external_temperature_input": 20}
        self.assertEqual([call.args[1] for call in self.publish.await_args_list],
                         [remote, local, local, remote])

    async def test_removing_room_sensor_selects_radiator_at_startup(self):
        self.room.room_sensor = None
        await self.coordinator._mirror_sensor(self.room, force=True)
        self.assertEqual(self.publish.await_args.args[1], {"temperature_sensor_select": "local_temperature"})

    async def test_refresh_does_not_keep_a_frozen_reading_alive(self):
        self.state.last_changed = self.state.last_reported - timedelta(days=1)
        await self.coordinator._mirror_sensor(self.room)
        self.state.last_reported -= timedelta(hours=17)
        self.coordinator._refresh_room_sensors(None)
        await self.tasks.pop()
        self.assertEqual(self.publish.await_args.args[1], {"temperature_sensor_select": "local_temperature"})
        self.state.last_reported = datetime.now(timezone.utc)
        await self.coordinator._mirror_sensor(self.room)
        self.assertEqual(self.publish.await_args.args[1]["external_temperature_input"], 20)
        self.assertEqual(self.publish.await_count, 3)

    async def test_timeout_can_be_disabled_for_change_only_sensors(self):
        self.room.sensor_timeout = timedelta(0)
        self.state.last_reported -= timedelta(days=1)
        await self.coordinator._mirror_sensor(self.room)
        self.assertEqual(self.publish.await_args.args[1]["external_temperature_input"], 20)

    async def test_uses_celsius_and_rejects_non_temperature_readings(self):
        for unit, raw, expected in (("°F", "68", 20), ("K", "293.15", 20),
                                    ("°C", "18.37", 18.4), (None, "21", 21),
                                    ("%", "65", None), ("°C", "nan", None)):
            with self.subTest(unit=unit, raw=raw):
                self.state.attributes["unit_of_measurement"] = unit
                self.state.state = raw
                await self.coordinator._mirror_sensor(self.room, force=True)
                payload = self.publish.await_args.args[1]
                self.assertEqual(payload.get("external_temperature_input"), expected)
                self.assertEqual(payload["temperature_sensor_select"],
                                 "local_temperature" if expected is None else "remote_temperature")
