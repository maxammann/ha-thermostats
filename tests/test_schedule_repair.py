"""Verify schedule repair ordering and MQTT traffic limits."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_override_mqtt import load_integration


class ScheduleRepairTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.trv = trv = load_integration()
        self.clock = self.enterContext(patch.object(trv, "datetime", wraps=datetime))
        self.clock.now.return_value = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"), states={})
        raw = {
            "name": "Room", "friendly_name": "TRV",
            "schedule": {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS},
        }
        self.c = trv.Coordinator(hass, {"rooms": [raw]})
        self.room = trv.Room(raw, 60, None)
        self.publish = self.c._publish = AsyncMock()
        await self.upload()

    async def upload(self):
        self.publish.reset_mock()
        await self.c._write_schedule(self.room)
        self.assertEqual(self.published_days(), list(self.trv.DAYS))
        self.publish.reset_mock()

    def published_days(self):
        return [
            next(iter(call.args[1])).removeprefix("weekly_schedule_")
            for call in self.publish.await_args_list
        ]

    async def report(self, **days):
        payload = {"system_mode": "auto"}
        payload.update({f"weekly_schedule_{d}": value for d, value in days.items()})
        await self.c._handle_report(self.room, payload, self.clock.now.return_value)

    async def tick(self, minutes=5):
        self.clock.now.return_value += timedelta(minutes=minutes)
        await self.c._repair_schedule(self.room)

    async def test_stuck_monday_cannot_starve_other_days(self):
        await self.report(**{day: "00:00/22" for day in self.trv.DAYS})
        await self.tick(4)
        self.publish.assert_not_awaited()
        with self.assertLogs(self.trv._LOGGER, level="WARNING"):
            await self.tick(1)
            await self.tick(0)
            self.assertEqual(self.published_days(), ["monday"])
            for _ in range(7):
                await self.tick()
        self.assertEqual(self.published_days(), [*self.trv.DAYS, "monday"])

    async def test_silent_days_receive_only_one_retry_after_feedback(self):
        await self.tick(120)
        self.publish.assert_not_awaited()
        await self.report()
        for _ in range(14):
            await self.tick()
        self.assertEqual(self.published_days(), list(self.trv.DAYS))
        await self.upload()
        await self.report()
        await self.tick()
        self.assertEqual(self.published_days(), ["monday"])

    async def test_skip_confirmed_days_and_stop_after_repair(self):
        days = {day: "00:00/16 00:00/16" for day in self.trv.DAYS}
        days.pop("tuesday")
        days["friday"] = "00:00/18"
        await self.report(**days)
        await self.tick()
        with self.assertLogs(self.trv._LOGGER, level="WARNING"):
            await self.tick()
        await self.report(friday="00:00/16")
        await self.tick()
        self.assertEqual(self.published_days(), ["tuesday", "friday"])

    async def test_transport_failure_still_advances_and_backs_off(self):
        await self.report()
        self.publish.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.tick()
        self.publish.side_effect = None
        await self.tick(1)
        await self.tick(4)
        self.assertEqual(self.published_days(), ["monday", "tuesday"])
