"""Reproduce silent valves and partial failures without a real MQTT broker."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_override_mqtt import load_integration


T0 = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


class ReportLossTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = load_integration().RoomController

    def test_silent_after_manual_expiry_default_does_not_claim_schedule(self):
        room = self.controller()
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0)
        now = T0 + 17 * HOUR
        self.assertEqual(room.reconcile(now)[0].payload, {"system_mode": "auto"})
        self.assertEqual(room.status_reason(now), "waiting")
        self.assertEqual(room.report_problem(now), "mode_timeout")
        self.assertEqual(room.reconcile(now + 4 * MINUTE), [])
        self.assertEqual(room.reconcile(now + 5 * MINUTE)[0].payload, {"system_mode": "auto"})
        room.observe({"system_mode": "auto"}, now + 6 * MINUTE)
        self.assertEqual(room.status_reason(now + 6 * MINUTE), "schedule")

    def test_partial_reports_and_cached_timestamps_do_not_extend_mode_lifetime(self):
        for stamp in (T0.isoformat(), int(T0.timestamp() * 1000)):
            with self.subTest(stamp=stamp):
                room = self.controller(off_on_report_loss=True)
                room.observe({"system_mode": "auto", "last_seen": stamp}, T0)
                room.observe({"occupied_heating_setpoint": 22}, T0 + HOUR)
                room.observe({"system_mode": "auto", "last_seen": stamp}, T0 + 119 * MINUTE)
                self.assertEqual(room.reconcile(T0 + 119 * MINUTE), [])
                self.assertEqual(room.reconcile(T0 + 2 * HOUR)[0].payload, {"system_mode": "off"})
                self.assertEqual(room.stop_reason, "mode_timeout")
                self.assertEqual(room.reconcile(T0 + 121 * MINUTE), [])

    def test_heat_reports_continuing_after_manual_expiry_trigger_off(self):
        room = self.controller(off_on_report_loss=True, manual_minutes=60)
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0)
        self.assertEqual(room.reconcile(T0 + HOUR)[0].payload, {"system_mode": "auto"})
        for m in range(1, 6):
            now = T0 + HOUR + m * MINUTE
            room.observe({"system_mode": "heat"}, now)
            command = room.reconcile(now)[0]
            self.assertEqual(command.payload["system_mode"], "auto" if m < 5 else "off")
        self.assertEqual(room.stop_reason, "mode_unconfirmed")
        room.observe({"system_mode": "off"}, now + MINUTE)
        self.assertEqual(room.reconcile(now + MINUTE), [])
        self.assertEqual(room.status_reason(now + MINUTE), "stopped")
        room.observe({"system_mode": "heat"}, now + 2 * MINUTE)
        self.assertEqual(room.reconcile(now + 2 * MINUTE)[0].payload, {"system_mode": "off"})
        self.assertIsNone(room.manual_until)

    def test_setpoint_failure_is_independent_of_mode_ack(self):
        room = self.controller(off_on_report_loss=True)
        room.observe({"system_mode": "auto", "occupied_heating_setpoint": 25}, T0)
        room.set_flags(vacation=True, paused=False, fallback_temperature=16)
        room.reconcile(T0)
        room.observe({"system_mode": "heat", "occupied_heating_setpoint": "nan"}, T0 + MINUTE)
        self.assertEqual(room.reconcile(T0 + 5 * MINUTE)[0].payload, {"system_mode": "off"})
        self.assertEqual(room.stop_reason, "target_unconfirmed")

    def test_healthy_slow_reply_and_cancelled_hold_do_not_trip(self):
        for cancel in (False, True):
            room = self.controller(off_on_report_loss=True)
            room.observe({"system_mode": "auto"}, T0)
            room.set_flags(vacation=True, paused=False, fallback_temperature=16)
            room.reconcile(T0)
            if cancel:
                room.set_flags(vacation=False, paused=False, fallback_temperature=16)
            else:
                room.observe({"system_mode": "heat", "occupied_heating_setpoint": 16}, T0 + 4 * MINUTE)
            room.reconcile(T0 + 5 * MINUTE)
            self.assertIsNone(room.stop_reason)

    def test_unknown_valve_has_startup_grace_and_backs_off_both_writes(self):
        room = self.controller(off_on_report_loss=True)
        room.set_flags(vacation=True, paused=False, fallback_temperature=16)
        self.assertEqual(len(room.reconcile(T0)[0].payload), 2)
        self.assertEqual(room.reconcile(T0 + MINUTE), [])
        self.assertEqual(len(room.reconcile(T0 + 5 * MINUTE)[0].payload), 2)
        self.assertEqual(room.reconcile(T0 + 2 * HOUR)[0].payload, {"system_mode": "off"})

    def test_no_phantom_override_on_return_and_no_unbounded_long_manual_hold(self):
        room = self.controller()
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0 + 17 * HOUR)
        self.assertIsNone(room.manual_until)
        room = self.controller(off_on_report_loss=True, manual_minutes=240)
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0)
        self.assertEqual(room.reconcile(T0 + 2 * HOUR)[0].payload, {"system_mode": "off"})
        self.assertIsNone(room.manual_until)


class StopRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_loss_opt_in_requires_boolean_and_dry_run_never_writes(self):
        trv = load_integration()
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"), states={})
        with self.assertRaises(ValueError):
            trv.Coordinator(hass, {"rooms": [], "off_on_report_loss": "false"})
        raw = {
            "name": "Room", "friendly_name": "TRV",
            "schedule": {d: [{"at": "00:00", "temperature": 16}] for d in trv.DAYS},
        }
        c = trv.Coordinator(hass, {"rooms": [raw], "off_on_report_loss": True})
        c.stop_store = AsyncMock()
        trv.mqtt.async_publish = AsyncMock()
        room = trv.Room(raw, 60, None)
        room.controller.off_on_report_loss = True
        room.controller.observe({"system_mode": "auto"}, T0)
        with patch.object(trv, "datetime", wraps=datetime) as clock:
            clock.now.return_value = T0 + 17 * HOUR
            with self.assertLogs(trv._LOGGER, level="WARNING"):
                await c._locked_reconcile(room)
        c.stop_store.async_save.assert_not_awaited()
        trv.mqtt.async_publish.assert_awaited_once()
        self.assertEqual(trv.mqtt.async_publish.await_args.args[1], "zigbee2mqtt/TRV/get")

    async def test_only_affected_room_stops_and_restart_requires_explicit_resume(self):
        trv = load_integration()
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"), bus=Mock(), states={})
        trv.mqtt.async_wait_for_mqtt_client = AsyncMock(return_value=True)
        trv.mqtt.async_subscribe = AsyncMock()
        raw = {
            "dry_run": False, "off_on_report_loss": True,
            "rooms": [
                {"name": name, "friendly_name": name,
                 "schedule": {d: [{"at": "00:00", "temperature": 16}] for d in trv.DAYS}}
                for name in ("A", "B")
            ],
        }

        async def start(stops):
            c = trv.Coordinator(hass, raw)
            c.stop_store = AsyncMock()
            c.stop_store.async_load.return_value = stops
            c.store = c.schedule_store = AsyncMock()
            c.store.async_load.return_value = {}
            c._publish = AsyncMock()
            await c.start()
            return c

        with patch.object(trv, "datetime", wraps=datetime) as clock:
            clock.now.return_value = T0
            c = await start({})
            a, b = c.rooms.values()
            c._publish.reset_mock()
            a.controller.observe({"system_mode": "auto"}, T0)
            clock.now.return_value = now = T0 + 17 * HOUR
            b.controller.observe({"system_mode": "auto"}, now)
            with self.assertLogs(trv._LOGGER, level="WARNING"):
                await c._locked_reconcile(a)
                await c._locked_reconcile(b)
            self.assertEqual(len(c._publish.await_args_list), 2)
            self.assertEqual(c._publish.await_args_list[0].args[:2], (a, {"system_mode": "off"}))
            self.assertEqual(c._publish.await_args_list[1].kwargs["suffix"], "get")
            c.stop_store.async_save.assert_awaited_once_with({"A": "mode_timeout"})
            c = await start({"A": "mode_timeout"})
            self.assertEqual(c._publish.await_args_list[0].args[1], {"system_mode": "off"})
            a = c.rooms["A"]
            action = SimpleNamespace(data={"room": "A"})
            with self.assertRaises(ValueError):
                await c.resume(action)
            c._publish.reset_mock()
            await c._handle_report(a, {"system_mode": "off"}, now)
            c._publish.assert_not_awaited()
            await c.resume(action)
            c.stop_store.async_save.assert_awaited_once_with({})
            c._publish.assert_awaited_once_with(a, {"system_mode": "auto"}, "weekly schedule")
