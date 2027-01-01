"""Verify Auto with simulated valve reports, local schedules and the HA timer."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_override_mqtt import load_integration


START = datetime(2026, 12, 14, 8, tzinfo=timezone.utc)  # 09:00 Monday in Berlin
MINUTE = timedelta(minutes=1)
AUTO = {"system_mode": "auto", "occupied_heating_setpoint": 20}


class ActiveScheduleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trv = trv = load_integration()
        self.clock = self.enterContext(patch.object(trv, "datetime", wraps=datetime))
        self.clock.now.return_value = START
        self.tasks = []
        self.hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="Europe/Berlin"),
            states={}, async_create_task=self.tasks.append,
        )
        week = {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS}
        for day in ("saturday", "sunday"):
            week[day] += [{"at": "09:00", "temperature": 20}, {"at": "11:00", "temperature": 16}]
        raw = {"name": "Room", "friendly_name": "TRV", "schedule": week}
        self.c = trv.Coordinator(self.hass, {
            "rooms": [raw], "global_vacation": "input_boolean.away", "pause": "input_boolean.pause",
        })
        self.room = trv.Room(raw, 60, None)
        self.c.rooms["Room"] = self.room
        self.receive = self.c._message_handler(self.room)
        self.publish = trv.mqtt.async_publish = AsyncMock()
        self.notify = trv.persistent_notification

    async def at(self, minute, report=None, *, retained=False):
        now = self.clock.now.return_value = START + minute * MINUTE
        if report is None:
            self.c._timer(now)
        else:
            self.receive(SimpleNamespace(payload=json.dumps(report), retain=retained))
        while self.tasks:
            await self.tasks.pop(0)

    def snapshot(self):
        path = Path(self.trv.__file__).parent / "sensor.py"
        spec = importlib.util.spec_from_file_location("trv_for_test.sensor", path)
        sensor = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            "trv_for_test": self.trv,
            "homeassistant.components.sensor": SimpleNamespace(SensorEntity=object, SensorDeviceClass=Mock()),
            "homeassistant.core": Mock(), "homeassistant.helpers.entity_platform": Mock(),
            "homeassistant.helpers.typing": Mock(),
        }):
            spec.loader.exec_module(sensor)
        sensor.datetime = self.clock
        return sensor.ControlReasonSensor(self.c, self.room)

    async def test_status_uses_local_holiday_target_before_utc_midnight(self):
        self.room.week["holiday"] = (self.trv.Transition(0, 19),)
        self.room.controller.observed_mode = "auto"
        self.clock.now.return_value = datetime(2026, 12, 31, 23, tzinfo=timezone.utc)
        attrs = self.snapshot().extra_state_attributes
        self.assertEqual(attrs["holiday"], "Neujahr")
        self.assertEqual(attrs["scheduled_temperature"], 19)
        self.assertEqual(attrs["requested_mode"], "auto")

    async def test_weekend_target_on_monday_queries_then_notifies_and_recovers(self):
        await self.at(0, AUTO)
        await self.at(4)
        self.publish.assert_not_awaited()
        await self.at(5)
        self.publish.assert_awaited_once()
        call = self.publish.await_args
        self.assertEqual(call.args[1], "zigbee2mqtt/TRV/get")
        self.assertEqual(json.loads(call.args[2]), {"system_mode": "", "occupied_heating_setpoint": ""})
        await self.at(6, {"system_mode": "auto"})
        await self.at(7, {"occupied_heating_setpoint": 20})
        await self.at(9)
        self.notify.async_create.assert_not_called()
        self.trv.ir.async_create_issue.assert_not_called()
        await self.at(10)
        await self.at(11, AUTO)
        self.notify.async_create.assert_called_once()
        self.trv.ir.async_create_issue.assert_called_once()
        issue = self.trv.ir.async_create_issue.call_args
        self.assertEqual(issue.args[1:], ("trv_schedule", "schedule_mismatch:Room"))
        self.assertEqual(issue.kwargs["translation_placeholders"], {
            "room": "Room", "reported": "20", "scheduled": "16",
        })
        sensor = self.snapshot()
        self.assertEqual(sensor.native_value, "Zeitplanabweichung")
        attrs = sensor.extra_state_attributes
        self.assertEqual((attrs["requested_mode"], attrs["scheduled_temperature"], attrs["reported_target"]),
                         ("auto", 16, 20))
        self.assertEqual(attrs["matching_weekdays"], ["Samstag", "Sonntag"])
        await self.at(12, {"occupied_heating_setpoint": 16})
        self.trv.ir.async_delete_issue.assert_called_once_with(*issue.args)
        self.assertEqual(self.snapshot().native_value, "Zeitplan")
        self.notify.async_dismiss.assert_called_once_with(
            self.hass, self.notify.async_create.call_args.kwargs["notification_id"],
        )
        self.publish.assert_awaited_once()

    async def test_no_alert_from_stale_or_partial_confirmation(self):
        await self.at(0, AUTO)
        await self.at(5)
        await self.at(6, AUTO, retained=True)
        await self.at(7, {**AUTO, "last_seen": START.isoformat()})
        await self.at(8, {"system_mode": "auto", "occupied_heating_setpoint": "nan"})
        await self.at(10)
        await self.at(10.5)
        self.notify.async_create.assert_not_called()
        self.trv.ir.async_create_issue.assert_not_called()
        self.assertEqual(self.publish.await_count, 2)
        await self.at(11, {**AUTO, "last_seen": int((START + 11 * MINUTE).timestamp() * 1000)})
        self.notify.async_create.assert_called_once()

    async def test_matching_response_cancels_the_alert(self):
        await self.at(0, AUTO)
        await self.at(5)
        await self.at(6, {"system_mode": "auto", "occupied_heating_setpoint": 16})
        await self.at(11)
        self.notify.async_create.assert_not_called()
        self.publish.assert_awaited_once()

    async def test_unmatched_target_does_not_blame_the_clock_and_pause_dismisses(self):
        unusual = {**AUTO, "occupied_heating_setpoint": 23}
        await self.at(0, unusual)
        await self.at(5)
        await self.at(6, unusual)
        await self.at(10)
        self.assertNotIn("Wochentag", self.notify.async_create.call_args.args[1])
        self.hass.states["input_boolean.pause"] = SimpleNamespace(state="on")
        await self.at(11)
        self.notify.async_dismiss.assert_called_once()
        self.assertEqual(self.snapshot().native_value, "Pausiert")

    async def test_manual_override_pause_and_vacation_suppress_checks(self):
        for index, mode in enumerate(("manual", "pause", "away")):
            with self.subTest(mode=mode):
                start = index * 15
                self.hass.states.clear()
                await self.at(start, AUTO)
                if mode == "manual":
                    await self.at(start + 1, {"system_mode": "heat", "occupied_heating_setpoint": 24})
                else:
                    self.hass.states[f"input_boolean.{mode}"] = SimpleNamespace(state="on")
                    await self.at(start + 1)
                    # Acknowledge the controller's hold so missing reports are
                    # not a second, independent reason to query the valve.
                    await self.at(start + 2, {
                        "system_mode": "heat", "occupied_heating_setpoint": 16 if mode == "away" else 20,
                    })
                await self.at(start + 6)
                await self.at(start + 12)
                self.assertIsNone(self.room.verification.warning)
                self.publish.assert_not_awaited()
                self.notify.async_create.assert_not_called()

    async def test_schedule_transition_detected_without_a_new_valve_report(self):
        self.room.week["monday"] = self.room.week["saturday"]
        await self.at(-1, {"system_mode": "auto", "occupied_heating_setpoint": 16})
        await self.at(0)
        await self.at(5)
        self.publish.assert_awaited_once()
        await self.at(6, {"system_mode": "auto", "occupied_heating_setpoint": 16})
        await self.at(10)
        self.notify.async_create.assert_called_once()
        await self.at(120)
        self.notify.async_dismiss.assert_called_once()
