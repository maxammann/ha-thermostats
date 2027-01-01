"""Replay a late interview followed by Saturday's target on Monday."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_override_mqtt import load_integration


START = datetime(2026, 12, 14, 8, tzinfo=timezone.utc)  # 09:00 in Berlin
PREFIX = "test/zigbee"
RESTART = f"{PREFIX}/bridge/request/restart"
VALVE = {
    "friendly_name": "A", "ieee_address": "addr-A", "supported": True,
    "model_id": "TRVZB", "interview_state": "SUCCESSFUL",
}
SECOND = {**VALVE, "friendly_name": "B", "ieee_address": "addr-B"}
MISSING = {**VALVE, "supported": False, "model_id": None}
REPORT = {
    "system_mode": "auto", "occupied_heating_setpoint": 20,
    **{f"weekly_schedule_{d}": "00:00/16" for d in (
        "monday", "tuesday", "wednesday", "thursday", "friday", "sunday",
    )},
    "weekly_schedule_saturday": "00:00/16 09:00/20 11:00/16",
}


class ClockRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.trv = trv = load_integration()
        self.clock = self.enterContext(patch.object(trv, "datetime", wraps=datetime))
        self.enterContext(patch.object(trv.clock_recovery, "datetime", self.clock))
        self.clock.now.return_value = START
        self.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Berlin"),
                                    bus=Mock(), states=Mock())
        self.hass.states.get.return_value = None
        self.hass.states.async_all.return_value = []
        week = {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS}
        week["saturday"] += [{"at": "09:00", "temperature": 20}, {"at": "11:00", "temperature": 16}]
        self.config = {
            "rooms": [{"name": name, "friendly_name": name, "schedule": week} for name in "AB"],
            "mqtt_prefix": PREFIX, "dry_run": False, "restart_on_clock_mismatch": True,
        }
        self.store = AsyncMock()
        self.store.async_load.return_value = None
        self.callbacks = {}

        async def subscribe(hass, topic, handler, qos):
            self.callbacks[topic] = handler
            return Mock()

        trv.mqtt.async_wait_for_mqtt_client = AsyncMock(return_value=True)
        trv.mqtt.async_subscribe = subscribe
        self.publish = trv.mqtt.async_publish = AsyncMock()
        trv.Store.side_effect = lambda hass, version, key: (
            self.store if key.endswith(".clock_recovery") else AsyncMock(async_load=AsyncMock(return_value={}))
        )
        await self.start()

    async def start(self):
        self.c = self.trv.Coordinator(self.hass, self.config)
        await self.c.start()
        self.publish.reset_mock()

    def bridge(self, topic, data, retained=False):
        path = f"{PREFIX}/bridge/{topic}"
        self.callbacks[path](SimpleNamespace(topic=path, payload=json.dumps(data), retain=retained))

    def late(self, initial=MISSING, recovered=VALVE, retained=False):
        self.bridge("state", {"state": "online"}, retained)
        self.bridge("devices", [initial, SECOND], retained)
        self.bridge("devices", [recovered, SECOND])
        self.bridge("event", {"type": "device_interview", "data": {
            "friendly_name": "A", "status": "successful", "supported": True,
        }})

    async def at(self, minute, report=None, name="A", *, timestamp=True):
        now = self.clock.now.return_value = START + timedelta(minutes=minute)
        room = self.c.rooms[name]
        if report is None:
            await self.c._locked_reconcile(room)
        else:
            data = {"last_seen": now.isoformat(), **report} if timestamp else report
            await self.c._handle_report(room, data, now)

    async def mismatch(self, report=REPORT, name="A"):
        await self.at(0, report, name)
        await self.at(5, name=name)
        await self.at(6, report, name)
        await self.at(10, name=name)

    def restarts(self):
        return [call for call in self.publish.await_args_list if call.args[1] == RESTART]

    async def test_only_after_live_confirmation_then_once_across_bridge_and_ha_restart(self):
        self.late()
        await self.mismatch()
        self.assertEqual([x.args[1] for x in self.publish.await_args_list], [f"{PREFIX}/A/get"] * 2)
        await self.at(10.1, {**REPORT, "last_seen": START.isoformat()})
        await self.at(10.2, {**REPORT, "last_seen": None})
        self.assertFalse(self.restarts())
        await self.at(10.5, REPORT)
        self.publish.assert_awaited_with(self.hass, RESTART, "", qos=0, retain=False)
        self.store.async_save.assert_awaited_once()
        saved = self.store.async_save.await_args.args[0]
        self.assertEqual(datetime.fromisoformat(saved["blocked_until"]), START + timedelta(days=1, minutes=10.5))
        self.late()
        await self.at(11, REPORT)
        self.assertEqual(len(self.restarts()), 1)
        self.c.stop()
        self.store.async_load.return_value = saved
        await self.start()
        self.late()
        await self.mismatch()
        await self.at(11, REPORT)
        self.assertFalse(self.restarts())

    async def test_alert_only_by_default_in_dry_run_and_with_string_flags(self):
        for dry, option in ((False, None), (True, True), (False, "true"), (0, True)):
            config = {**self.config, "dry_run": dry, "restart_on_clock_mismatch": option}
            self.assertIsNone(self.trv.Coordinator(self.hass, config).clock_recovery)

    async def test_retained_normal_or_replaced_device_cannot_arm_recovery(self):
        for kwargs in ({"retained": True}, {"initial": VALVE},
                       {"recovered": {**VALVE, "ieee_address": "other"}}):
            self.late(**kwargs)
            await self.mismatch()
            await self.at(11, REPORT)
            self.assertFalse(self.restarts())
            await self.start()

    async def test_no_restart_without_timestamp_or_for_split_reports(self):
        self.late()
        await self.mismatch()
        await self.at(10.2, REPORT, timestamp=False)
        await self.at(10.4, {"system_mode": "auto"})
        await self.at(10.6, {"occupied_heating_setpoint": 20})
        await self.at(11)
        self.assertFalse(self.restarts())
        self.assertIsNotNone(self.c.rooms["A"].verification.warning)

    async def test_cancel_pending_probe_on_pause_or_vacation(self):
        for flag in ("pause", "global_vacation"):
            setattr(self.c, flag, "input_boolean.test")
            self.late()
            await self.mismatch()
            self.hass.states.get.return_value = SimpleNamespace(state="on")
            await self.at(11, REPORT)
            self.assertFalse(self.restarts())
            self.assertIsNone(self.c.rooms["A"].verification.warning)
            self.hass.states.get.return_value = None
            await self.start()

    async def test_reject_wrong_offset_stale_plan_uncertain_inventory_and_expired_probe(self):
        for issue in ("offset", "plan", "unknown", "offline", "expired", "update", "ota", "manual", "fixed"):
            with self.subTest(issue=issue):
                self.late()
                extra = {
                    "offset": {"occupied_heating_setpoint": 19},
                    "plan": {"weekly_schedule_monday": "00:00/20"},
                }.get(issue, {})
                await self.mismatch({**REPORT, **extra})
                if issue == "unknown":
                    self.bridge("devices", [VALVE, {**SECOND, "supported": False}])
                if issue == "offline":
                    self.bridge("state", "offline")
                if issue == "update":
                    self.hass.states.async_all.return_value = [SimpleNamespace(attributes={"in_progress": True})]
                if issue == "ota":
                    await self.at(10.5, {"update": {"state": "updating"}}, "B")
                if issue == "manual":
                    extra["system_mode"] = "heat"
                if issue == "fixed":
                    extra["occupied_heating_setpoint"] = 16
                await self.at(13 if issue == "expired" else 11, {**REPORT, **extra})
                self.assertFalse(self.restarts())
                self.hass.states.async_all.return_value = []
                await self.start()

    async def test_saving_must_succeed_and_bridge_must_still_be_online(self):
        self.late()
        await self.mismatch()
        self.store.async_save.side_effect = OSError("no space")
        with self.assertLogs("trv_for_test.clock_recovery", level="ERROR"):
            await self.at(11, REPORT)
        self.assertFalse(self.restarts())
        await self.start()
        self.late()
        await self.mismatch()
        self.store.async_save.side_effect = lambda _: self.bridge("state", "offline")
        await self.at(11, REPORT)
        self.assertFalse(self.restarts())

    async def test_vacation_activated_while_saving_cancels_the_restart(self):
        self.c.global_vacation = "input_boolean.vacation"
        self.late()
        await self.mismatch()

        async def enter_vacation(_):
            self.hass.states.get.return_value = SimpleNamespace(state="on")

        self.store.async_save.side_effect = enter_vacation
        await self.at(11, REPORT)
        self.store.async_save.assert_awaited_once()
        self.assertFalse(self.restarts())

    async def test_two_simultaneous_rooms_share_one_restart(self):
        self.bridge("state", "online")
        self.bridge("devices", [MISSING, {**SECOND, "supported": False}])
        self.bridge("devices", [VALVE, SECOND])
        await self.mismatch()
        await self.mismatch(name="B")
        saving = asyncio.Event()
        resume = asyncio.Event()

        async def hold_save(_):
            saving.set()
            await resume.wait()

        self.store.async_save.side_effect = hold_save
        first = asyncio.create_task(self.at(11, REPORT))
        await asyncio.wait_for(saving.wait(), 1)
        await self.at(11, REPORT, "B")
        self.assertFalse(self.restarts())
        resume.set()
        await first
        self.assertEqual(len(self.restarts()), 1)
        self.store.async_save.assert_awaited_once()
