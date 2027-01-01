"""The planner has eight days. The physical TRV still has seven."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_override_mqtt import load_integration


def day(temperature):
    return [{"at": "00:00", "temperature": temperature}]


class HolidayTests(unittest.TestCase):
    def setUp(self):
        self.trv = load_integration()

    def test_baden_wuerttemberg_statutory_holidays(self):
        first = date(2027, 1, 1)
        dates = [first + timedelta(days=n) for n in range(365)]
        self.assertEqual(
            [d.strftime("%m-%d") for d in dates if self.trv.holiday_name(d)],
            ["01-01", "01-06", "03-26", "03-29", "05-01", "05-06", "05-17",
             "05-27", "10-03", "11-01", "12-25", "12-26"],
        )
        self.assertEqual(self.trv.holiday_name(date(2028, 6, 15)), "Fronleichnam")
        self.assertEqual(self.trv.holiday_name(date(2024, 4, 1)), "Ostermontag")

    def test_legacy_week_is_editable_without_aliasing_sunday(self):
        raw = {d: day(16) for d in self.trv.DAYS}
        raw["sunday"] = day(18)
        plan = self.trv.serialize_week(self.trv.parse_week(raw))
        self.assertEqual(plan["holiday"], plan["sunday"])
        plan["holiday"][0]["temperature"] = 20
        self.assertEqual(plan["sunday"], day(18))
        self.assertEqual(self.trv.serialize_week(self.trv.parse_week(plan)), plan)
        with self.assertRaises(ValueError):
            self.trv.parse_week({**raw, "holiday": day(18.25)})
        with self.assertRaises(ValueError):
            self.trv.parse_week({**raw, "holidays": day(19)})
        with self.assertRaises(ValueError):
            self.trv.parse_week({k: v for k, v in plan.items() if k != "sunday"})

    def test_consecutive_holidays_override_weekends_then_restore(self):
        raw = {d: day(16) for d in self.trv.DAYS}
        week = self.trv.parse_week({**raw, "holiday": day(20)})
        for n, days in [(24, ["saturday"]), (25, ["saturday", "sunday"]),
                        (26, ["sunday"]), (27, [])]:
            plan = self.trv.valve_week(week, date(2027, 12, n))
            self.assertEqual(list(plan), list(self.trv.DAYS))
            self.assertEqual([d for d in plan if plan[d] == week["holiday"]], days)
        self.assertEqual(week["saturday"][0].temperature, 16)


class HolidayCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trv = trv = load_integration()
        self.clock = self.enterContext(patch.object(trv, "datetime", wraps=datetime))
        self.now = datetime(2026, 12, 31, 23, tzinfo=timezone.utc)  # Jan 1 in Berlin
        self.clock.now.return_value = self.now
        self.tasks = []
        hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="Europe/Berlin"),
            states={}, async_create_task=self.tasks.append,
        )
        self.week = {d: day(16) for d in trv.DAYS}
        self.week["holiday"] = day(19) + [{"at": "09:15", "temperature": 21}]
        self.raw = {"name": "Room", "friendly_name": "TRV", "schedule": self.week}
        self.c = trv.Coordinator(hass, {
            "rooms": [self.raw], "dry_run": False, "global_vacation": "input_boolean.away",
            "pause": "input_boolean.pause",
        })
        self.room = trv.Room(self.raw, self.c.manual_minutes, None)
        self.room.controller.observed_mode = "auto"
        self.c.rooms["Room"] = self.room
        self.c.store = self.c.schedule_store = AsyncMock()
        self.publish = self.c._publish = AsyncMock()

    async def tick(self, now):
        self.clock.now.return_value = now
        self.c._timer(now)
        while self.tasks:
            await self.tasks.pop(0)

    async def test_stage_then_restore_across_local_new_year(self):
        self.clock.now.return_value = self.now - timedelta(days=1, seconds=1)
        await self.c._write_schedule(self.room)
        self.assertEqual(self.publish.await_count, 7)
        self.publish.reset_mock()
        await self.tick(self.now - timedelta(days=1))
        self.publish.assert_awaited_once_with(
            self.room, {"weekly_schedule_friday": "00:00/19 09:15/21"}, "weekly schedule",
        )
        self.publish.reset_mock()
        await self.tick(self.now)
        data = self.c.schedule_data()
        self.assertEqual(data["holiday_name"], "Neujahr")
        self.assertTrue(data["holiday_active"])
        self.assertEqual(data["holiday_date"], "2027-01-01")
        self.assertEqual(data["rooms"][0]["week"], self.week)
        await self.tick(self.now + timedelta(hours=12))
        self.publish.assert_not_awaited()
        await self.tick(self.now + timedelta(days=1))
        self.publish.assert_awaited_once_with(
            self.room, {"weekly_schedule_friday": "00:00/16"}, "weekly schedule",
        )
        self.assertFalse(self.c.schedule_data()["holiday_active"])

    async def test_edit_reset_and_old_tab_save_on_holiday(self):
        await self.c.set_schedule("Room", {**self.week, "holiday": day(20)})
        self.assertEqual(self.publish.await_count, 7)
        payload = {k: v for call in self.publish.await_args_list for k, v in call.args[1].items()}
        self.assertEqual(set(payload), {f"weekly_schedule_{d}" for d in self.trv.DAYS})
        self.assertEqual(payload["weekly_schedule_friday"], "00:00/20")
        await self.c.set_schedule("Room", {d: day(17) for d in self.trv.DAYS})
        saved = self.c.schedule_store.async_save.await_args.args[0]["Room"]
        self.assertEqual(saved["holiday"], day(20))
        self.assertEqual(saved["friday"], day(17))
        await self.c.set_schedule("Room", None)
        self.assertEqual(self.c.schedule_data()["rooms"][0]["week"], self.week)
        self.assertEqual(self.room.sent_schedule["friday"], self.room.week["holiday"])

    async def test_verification_and_repair_expect_the_holiday_plan(self):
        await self.c._write_schedule(self.room)
        self.publish.reset_mock()
        self.clock.now.return_value = self.now + timedelta(hours=10)
        await self.c._handle_report(self.room, {
            "system_mode": "auto", "occupied_heating_setpoint": 21,
            "weekly_schedule_friday": "00:00/19 09:15/21",
        }, self.clock.now.return_value)
        await self.tick(self.now + timedelta(hours=11))
        self.publish.assert_not_awaited()
        self.room.reported_schedules["friday"] = "00:00/16"
        await self.tick(self.now + timedelta(hours=12))
        self.publish.assert_awaited_once_with(
            self.room, {"weekly_schedule_friday": "00:00/19 09:15/21"}, "weekly schedule",
        )

    async def test_failed_restore_is_retried_without_rewriting_other_days(self):
        await self.c._write_schedule(self.room)
        self.publish.reset_mock()
        self.publish.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            await self.tick(self.now + timedelta(days=1))
        self.publish.reset_mock(side_effect=True)
        await self.tick(self.now + timedelta(days=1, seconds=30))
        self.publish.assert_awaited_once_with(
            self.room, {"weekly_schedule_friday": "00:00/16"}, "weekly schedule",
        )

    async def test_manual_pause_and_vacation_keep_priority(self):
        await self.c._handle_report(self.room, {"system_mode": "heat"}, self.now)
        await self.tick(self.now + timedelta(hours=2))
        self.publish.assert_not_awaited()
        await self.tick(self.now + timedelta(hours=3))
        self.publish.assert_awaited_once_with(self.room, {"system_mode": "auto"}, "weekly schedule")
        self.c.hass.states["input_boolean.pause"] = SimpleNamespace(state="on")
        await self.tick(self.now + timedelta(hours=4))
        self.assertEqual(self.room.controller.pause_temperature, 19)
        self.c.hass.states["input_boolean.away"] = SimpleNamespace(state="on")
        await self.tick(self.now + timedelta(hours=5))
        self.assertEqual(self.publish.await_args.args[1]["occupied_heating_setpoint"], 16)

    async def test_urlaub_spans_midnight_and_overrides_holiday_until_both_switches_clear(self):
        global_away = self.c.global_vacation
        local_away = self.room.local_vacation = "input_boolean.room_away"
        self.clock.now.return_value = self.now - timedelta(hours=1)
        await self.c._write_schedule(self.room)
        self.publish.reset_mock()

        async def switch(entity, value):
            self.c.hass.states[entity] = SimpleNamespace(state=value)
            self.c._state_changed(SimpleNamespace(data={"entity_id": entity}))
            self.assertEqual(len(self.tasks), 1)
            await self.tasks.pop()

        hold = {"system_mode": "heat", "occupied_heating_setpoint": 16}
        await switch(global_away, "on")
        self.publish.assert_awaited_once_with(self.room, hold, "vacation")
        await self.c._handle_report(self.room, hold, self.clock.now.return_value)
        self.publish.reset_mock()
        await self.tick(self.now)
        await self.tick(self.now + timedelta(hours=10))
        self.assertEqual(self.c.schedule_data()["holiday_name"], "Neujahr")
        self.assertEqual(self.room.controller.status_reason(self.clock.now.return_value), "vacation")
        await switch(local_away, "on")
        await switch(global_away, "off")
        self.assertEqual(self.room.controller.status_reason(self.clock.now.return_value), "vacation")
        self.publish.assert_not_awaited()

        # Even if the valve reports the holiday target, local Urlaub wins.
        await self.c._handle_report(self.room, {
            "system_mode": "auto", "occupied_heating_setpoint": 21,
        }, self.clock.now.return_value)
        self.publish.assert_awaited_once_with(self.room, hold, "vacation")
        await self.c._handle_report(self.room, hold, self.clock.now.return_value)
        self.publish.reset_mock()
        await switch(local_away, "off")
        self.publish.assert_awaited_once_with(self.room, {"system_mode": "auto"}, "weekly schedule")
        self.assertEqual(self.room.sent_schedule["friday"], self.room.week["holiday"])
        self.assertEqual(self.room.controller.status_reason(self.clock.now.return_value), "schedule")
