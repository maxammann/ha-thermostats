"""Exercise the actual MQTT callback, storage and timer without a running HA."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch


def load_integration():
    """Stub only the HA imports needed to load the coordinator in isolation."""
    path = Path(__file__).parents[1] / "custom_components/trv_schedule/__init__.py"
    spec = importlib.util.spec_from_file_location("trv_for_test", path)
    integration = importlib.util.module_from_spec(spec)
    modules = {
        name: Mock() for name in (
            "voluptuous", "homeassistant.components", "homeassistant.config_entries",
            "homeassistant.const", "homeassistant.core", "homeassistant.helpers",
            "homeassistant.helpers.discovery",
            "homeassistant.helpers.service", "homeassistant.exceptions",
            "homeassistant.helpers.event", "homeassistant.helpers.storage", "trv_for_test.panel",
        )
    }
    modules["homeassistant.core"].callback = lambda function: function
    modules["homeassistant.exceptions"].ServiceValidationError = ValueError
    modules[spec.name] = integration
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(integration)
    return integration


class ManualOverrideMQTTTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_yaml_duration_overrides_default(self):
        trv = load_integration()
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        coordinator = trv.Coordinator(hass, {"manual_minutes": 60, "rooms": []})
        self.assertEqual(coordinator.manual_minutes, 60)

    async def test_report_queue_restart_and_timer(self):
        trv = load_integration()
        start = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
        deadline = start + timedelta(hours=3)
        tasks = []
        hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="UTC"), async_create_task=tasks.append
        )
        raw = {
            "name": "Office", "friendly_name": "Office",
            "schedule": {day: [{"at": "00:00", "temperature": 16}] for day in trv.DAYS},
        }
        coordinator = trv.Coordinator(hass, {"dry_run": False, "rooms": [raw]})
        coordinator.store = AsyncMock()
        coordinator._publish = AsyncMock()

        def start_room(saved_until=None):
            room = trv.Room(raw, coordinator.manual_minutes, saved_until)
            coordinator.rooms[room.name] = room
            return room, coordinator._message_handler(room)

        room, receive = start_room()
        auto = SimpleNamespace(payload='{"system_mode":"auto"}', retain=False)
        heat = SimpleNamespace(payload='{"system_mode":"heat"}', retain=False)
        with patch.object(trv, "datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            receive(auto)
            await tasks.pop()
            receive(SimpleNamespace(payload=heat.payload, retain=True))
            self.assertFalse(tasks)
            receive(heat)
            # Even if the task runs late, the override begins at receipt.
            clock.now.return_value = start + timedelta(minutes=5)
            await tasks.pop()
            saved = coordinator.store.async_save.await_args.args[0]
            self.assertEqual(saved, {"Office": deadline.isoformat()})

            room, receive = start_room(saved["Office"])
            receive(SimpleNamespace(payload=auto.payload, retain=True))
            self.assertFalse(tasks)
            coordinator._timer(clock.now.return_value)
            await tasks.pop()
            receive(heat)
            await tasks.pop()
            self.assertEqual(room.controller.manual_until, deadline)
            coordinator._publish.assert_not_awaited()

            clock.now.return_value = deadline
            coordinator._timer(deadline)
            await tasks.pop()
            # At the three-hour deadline the valve has also been silent for
            # over two hours. Send Auto once and query the overdue feedback.
            self.assertEqual(coordinator._publish.await_args_list, [
                call(room, {"system_mode": "auto"}, "weekly schedule"),
                call(room, {"system_mode": "", "occupied_heating_setpoint": ""},
                     "valve state query", suffix="get"),
            ])
            coordinator.store.async_save.assert_awaited_with({})
