"""Verify the Settings → Repairs lifecycle without a broker or physical valve."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_override_mqtt import load_integration


class RepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trv = trv = load_integration()
        self.hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="UTC"), states={}, bus=Mock(), data={},
            config_entries=Mock(), async_create_task=Mock(),
        )
        self.raw = {
            "name": "Küche 1", "friendly_name": "TRV", "room_sensor": "sensor.room",
            "schedule": {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS},
        }
        self.c = trv.Coordinator(self.hass, {"dry_run": False, "rooms": [self.raw]})
        self.room = trv.Room(self.raw, self.c.manual_minutes, None)
        self.c.rooms[self.room.name] = self.room
        self.c.store = AsyncMock()
        self.c.schedule_store = AsyncMock()
        self.publish = trv.mqtt.async_publish = AsyncMock()
        self.create = trv.ir.async_create_issue
        self.delete = trv.ir.async_delete_issue
        self.delay = trv.issues.async_call_later
        self.now = datetime.now(timezone.utc)

    def expire(self):
        hass, delay, callback = self.delay.call_args.args
        self.assertIs(hass, self.hass)
        self.assertEqual(delay, timedelta(minutes=10))
        callback(self.now + delay)

    def assert_issue(self, key, *, global_issue=False):
        self.create.assert_called_once()
        call = self.create.call_args
        issue_id = key if global_issue else f"{key}:{self.room.name}"
        self.assertEqual(call.args, (self.hass, self.trv.DOMAIN, issue_id))
        self.assertEqual(call.kwargs["translation_key"], key)
        self.assertFalse(call.kwargs["is_fixable"])
        self.delete.assert_not_called()
        return call.args

    async def test_invalid_config_and_successful_setup(self):
        trv = self.trv
        with self.assertLogs("trv_for_test", "ERROR"):
            self.assertFalse(await trv.async_setup(self.hass, {trv.DOMAIN: {"manual_minutes": 0}}))
        issue = self.assert_issue("setup_failed", global_issue=True)
        with patch.object(trv.Coordinator, "start", AsyncMock()), patch.object(
            trv, "async_register_panel", AsyncMock()
        ):
            self.assertTrue(await trv.async_setup(self.hass, {trv.DOMAIN: {"rooms": []}}))
        self.delete.assert_called_once_with(*issue)

    async def test_failed_setup_drops_partial_room_issues_and_keeps_startup_error(self):
        trv = self.trv
        trv.Store.return_value = AsyncMock()
        trv.Store.return_value.async_load.return_value = {}
        trv.mqtt.async_wait_for_mqtt_client = AsyncMock(return_value=True)
        trv.mqtt.async_subscribe = AsyncMock(return_value=Mock())
        self.publish.side_effect = RuntimeError("unavailable")
        with self.assertLogs("trv_for_test", "ERROR"):
            result = await trv.async_setup(
                self.hass, {trv.DOMAIN: {"rooms": [self.raw], "dry_run": False}},
            )
        self.assertFalse(result)
        self.delete.assert_called_once_with(self.hass, trv.DOMAIN, "mqtt_publish:Küche 1")
        self.assertEqual(self.create.call_args.kwargs["translation_key"], "setup_failed")

    async def test_dry_run_does_not_report_intentionally_skipped_writes(self):
        self.c.dry_run = True
        self.room.controller.observed_mode = "heat"
        self.room.reported_schedules["monday"] = "00:00/25"
        self.room.next_schedule_retry = self.now + timedelta(minutes=5)
        await self.c._locked_reconcile(self.room)
        self.delay.assert_not_called()
        self.publish.assert_not_awaited()
        self.create.assert_not_called()

    async def test_short_sensor_outage_recovers_and_shutdown_cancels_pending_check(self):
        await self.c._mirror_sensor(self.room)
        self.hass.states["sensor.room"] = SimpleNamespace(state="19")
        await self.c._mirror_sensor(self.room)
        self.delay.return_value.assert_called_once()
        self.hass.states.clear()
        await self.c._mirror_sensor(self.room)
        self.c.stop()
        self.assertEqual(self.delay.return_value.call_count, 2)
        self.create.assert_not_called()

    async def test_sustained_sensor_outage_does_not_repeat_or_send_extra_commands(self):
        await self.c._mirror_sensor(self.room)
        await self.c._mirror_sensor(self.room)
        self.delay.assert_called_once()
        self.create.assert_not_called()
        self.expire()
        await self.c._mirror_sensor(self.room)
        issue = self.assert_issue("room_sensor")
        self.publish.assert_awaited_once()
        self.hass.states["sensor.room"] = SimpleNamespace(state="20.5")
        await self.c._mirror_sensor(self.room)
        self.delete.assert_called_once_with(*issue)
        self.assertFalse(self.room.sensor_was_local)

    async def test_mode_retry_does_not_reset_grace_and_partial_report_cannot_clear(self):
        self.room.controller.observed_mode = "heat"
        await self.c._apply_policy(self.room)
        await self.c._apply_policy(self.room)
        self.delay.assert_called_once()
        self.expire()
        await self.c._handle_report(self.room, {"battery": 90}, self.now)
        issue = self.assert_issue("mode_unconfirmed")
        await self.c._handle_report(self.room, {"system_mode": "auto"}, self.now)
        self.delete.assert_called_once_with(*issue)

    async def test_stale_day_can_recover_during_retry_backoff(self):
        self.room.next_schedule_retry = self.now + timedelta(minutes=5)
        self.room.reported_schedules["monday"] = "00:00/25"
        await self.c._repair_schedule(self.room)
        self.expire()
        issue = self.assert_issue("stale_schedule")
        self.room.reported_schedules["monday"] = "00:00/16"
        await self.c._repair_schedule(self.room)
        self.delete.assert_called_once_with(*issue)
        self.publish.assert_not_awaited()

    async def test_opening_limit_warning_only_when_a_limit_is_in_use(self):
        report = {"system_mode": "auto", "smart_temperature_control": True}
        with self.assertLogs("trv_for_test", "WARNING"):
            await self.c._handle_report(self.room, report, self.now)
        self.create.assert_not_called()
        await self.c._handle_report(self.room, {"smart_temperature_control": False}, self.now)
        self.room.valve_settings = self.trv.ValveSettings.from_config(
            {"valve_limits": {"maximum_open_percent": 80}}
        )
        with self.assertLogs("trv_for_test", "WARNING"):
            await self.c._handle_report(self.room, report, self.now)
        await self.c._handle_report(self.room, report, self.now)
        issue = self.assert_issue("opening_limit")
        await self.c._handle_report(self.room, {"smart_temperature_control": False}, self.now)
        self.delete.assert_called_once_with(*issue)

    async def test_requested_adaptive_mode_does_not_raise_opening_limit(self):
        self.room.valve_settings = self.trv.ValveSettings.from_config({"smart_adaptive": True})
        report = {"system_mode": "auto", "smart_temperature_control": True}
        await self.c._handle_report(self.room, report, self.now)
        self.assertTrue(self.room.observed_smart_adaptive)
        self.assertFalse(self.room.smart_control_warned)
        self.create.assert_not_called()

    async def test_publish_failure_is_not_swallowed_and_another_room_cannot_clear_it(self):
        self.publish.side_effect = OSError("broker error")
        for _ in range(2):
            with self.assertRaises(OSError):
                await self.c._write_valve_settings(self.room)
        other = self.trv.Room({**self.raw, "name": "Other", "friendly_name": "B"}, 180, None)
        self.publish.side_effect = None
        await self.c._write_valve_settings(other)
        issue = self.assert_issue("mqtt_publish")
        await self.c._write_valve_settings(self.room)
        self.delete.assert_called_once_with(*issue)

    async def test_failed_plan_save_keeps_last_plan_and_deadline_save_is_independent(self):
        self.c.schedule_store.async_save.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.c.set_schedule(self.room.name, self.raw["schedule"])
        self.assertEqual(self.c.schedule_data()["rooms"][0]["source"], "yaml")
        self.publish.assert_not_awaited()
        self.room.controller.manual_until = self.now + timedelta(hours=3)
        await self.c._save_deadlines()
        issue = self.assert_issue("schedule_save", global_issue=True)
        self.c.schedule_store.async_save.side_effect = None
        await self.c.set_schedule(self.room.name, self.raw["schedule"])
        self.delete.assert_called_once_with(*issue)

    async def test_deadline_failure_clears_after_successful_write(self):
        self.room.controller.manual_until = self.now + timedelta(hours=3)
        self.c.store.async_save.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.c._save_deadlines()
        issue = self.assert_issue("deadline_save", global_issue=True)
        self.c.store.async_save.side_effect = None
        await self.c._save_deadlines()
        self.delete.assert_called_once_with(*issue)

    async def test_invalid_saved_week_warns_until_user_confirms_yaml(self):
        self.c.rooms.clear()
        self.c.store.async_load.return_value = {}
        self.c.schedule_store.async_load.return_value = {self.room.name: {"monday": []}}
        self.trv.mqtt.async_wait_for_mqtt_client = AsyncMock(return_value=True)
        self.trv.mqtt.async_subscribe = AsyncMock(return_value=Mock())
        with self.assertLogs("trv_for_test", "WARNING"):
            await self.c.start()
        issue = self.assert_issue("invalid_schedule")
        await self.c.set_schedule(self.room.name, None)
        self.delete.assert_called_once_with(*issue)

    def test_translations_have_matching_placeholders(self):
        def placeholders(text):
            return {name for _, name, _, _ in Formatter().parse(text) if name}

        root = Path(self.trv.__file__).parent / "translations"
        en, de = (
            json.loads((root / f"{lang}.json").read_text())["issues"] for lang in ("en", "de")
        )
        self.assertEqual(en.keys(), de.keys())
        for key in en:
            for field in ("title", "description"):
                self.assertEqual(placeholders(en[key][field]), placeholders(de[key][field]), key)
