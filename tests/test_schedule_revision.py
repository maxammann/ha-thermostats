"""Verify that the room revision guards storage and MQTT under contention."""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


class RevisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).parents[1] / "custom_components/trv_schedule/__init__.py"
        spec = importlib.util.spec_from_file_location("planner_test", path)
        trv = importlib.util.module_from_spec(spec)
        modules = {name: Mock() for name in (
            "voluptuous", "homeassistant.components", "homeassistant.config_entries",
            "homeassistant.const", "homeassistant.core", "homeassistant.exceptions",
            "homeassistant.helpers.service", "homeassistant.helpers.discovery",
            "homeassistant.helpers.event", "homeassistant.helpers.storage", "planner_test.panel",
        )}
        modules[spec.name] = trv
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(trv)
        rooms = [
            {"name": name, "friendly_name": name,
             "schedule": {d: [{"at": "00:00", "temperature": 16}] for d in trv.DAYS}}
            for name in ("A", "B")
        ]
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        self.c = trv.Coordinator(hass, {"rooms": rooms})
        self.c.rooms = {r["name"]: trv.Room(r, 60, None) for r in rooms}
        self.c.schedule_store = AsyncMock()
        self.c._write_schedule = AsyncMock()
        self.c._reconcile = AsyncMock()

    async def test_only_one_of_two_overlapping_saves_can_win(self):
        first, other = self.c.schedule_data()["rooms"]
        second = self.c.schedule_data()["rooms"][0]
        first["week"]["monday"][0]["temperature"] = 20
        second["week"]["tuesday"][0]["temperature"] = 21

        async def slow_save(_):
            await asyncio.sleep(0)

        self.c.schedule_store.async_save.side_effect = slow_save
        results = await asyncio.gather(*(
            self.c.set_schedule("A", tab["week"], tab["revision"]) for tab in (first, second)
        ), return_exceptions=True)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], ValueError)
        for revision in (None, second["revision"]):
            with self.assertRaises(ValueError):
                await self.c.set_schedule("A", None, revision)
        self.c.schedule_store.async_save.assert_awaited_once()
        self.c._write_schedule.assert_awaited_once()
        current, unchanged = self.c.schedule_data()["rooms"]
        self.assertEqual(current["week"], first["week"])
        self.assertNotEqual(current["revision"], first["revision"])
        self.assertEqual(other, unchanged)
        await self.c.set_schedule("A", None, current["revision"])
        self.assertEqual(self.c.schedule_data()["rooms"][0]["source"], "yaml")

    async def test_storage_failure_leaves_the_same_draft_retryable(self):
        room = self.c.schedule_data()["rooms"][0]
        self.c.schedule_store.async_save.side_effect = OSError
        with self.assertRaises(OSError):
            await self.c.set_schedule("A", room["week"], room["revision"])
        self.assertEqual(self.c.schedule_data()["rooms"][0], room)
        self.c._write_schedule.assert_not_awaited()
