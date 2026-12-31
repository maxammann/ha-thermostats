"""Replay Zigbee2MQTT bridge events, including delayed TRV interviews."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from test_override_mqtt import load_integration


HEALTHY = {"friendly_name": "valve-A", "supported": True, "interview_state": "SUCCESSFUL"}
UNKNOWN = {"friendly_name": "valve-A", "supported": False, "definition": None}


def interview(status, **extra):
    return {
        "type": "device_interview",
        "data": {"friendly_name": "valve-A", "status": status, **extra},
    }


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        trv = load_integration()
        self.notify = trv.bridge.persistent_notification
        self.registry = trv.ir
        self.delay = trv.issues.async_call_later
        self.callbacks = {}
        self.removers = []

        async def subscribe(hass, topic, handler, qos):
            self.callbacks[topic] = handler
            remove = Mock()
            self.removers.append(remove)
            return remove

        trv.mqtt.async_subscribe = subscribe
        trv.mqtt.async_wait_for_mqtt_client = AsyncMock(return_value=True)
        hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"), bus=Mock(), states={})
        config = {
            "mqtt_prefix": "house/zigbee/",
            "rooms": [
                {"name": name, "friendly_name": "valve-" + name,
                 "schedule": {d: [{"at": "00:00", "temperature": 16}] for d in trv.DAYS}}
                for name in ("A", "B")
            ],
        }
        trv.Store.return_value = AsyncMock()
        trv.Store.return_value.async_load.return_value = {}
        self.c = trv.Coordinator(hass, config)
        self.c._publish = AsyncMock()
        await self.c.start()
        self.c._publish.reset_mock()
        self.a, self.b = self.c.rooms.values()
        self.changed = Mock()
        self.c.subscribe("A", self.changed)

    def receive(self, topic, payload, retained=False):
        path = f"house/zigbee/bridge/{topic}"
        self.callbacks[path](SimpleNamespace(topic=path, payload=json.dumps(payload), retain=retained))

    def test_unsupported_then_supported_then_late_interview_warns_until_clean_start(self):
        self.receive("state", {"state": "online"})
        self.receive("devices", [UNKNOWN, {**HEALTHY, "friendly_name": "valve-B"}])
        self.receive("devices", [UNKNOWN])
        self.assertEqual(self.a.bridge_issue, "unsupported")
        self.assertIsNone(self.b.bridge_issue)
        self.changed.assert_called_once()
        self.notify.async_create.assert_called_once()
        self.registry.async_create_issue.assert_called_once()
        issue = self.registry.async_create_issue.call_args
        self.assertEqual(issue.args[1:], ("trv_schedule", "bridge:A"))
        self.assertEqual(issue.kwargs["translation_key"], "bridge_unsupported")
        # Z2M publishes the refreshed inventory before the interview event.
        self.receive("devices", [HEALTHY])
        self.receive("event", interview("successful", supported=True))
        self.assertEqual(self.a.bridge_issue, "late_interview")
        self.assertEqual(self.notify.async_create.call_count, 2)
        updated = self.registry.async_create_issue.call_args
        self.assertEqual(updated.args, issue.args)
        self.assertEqual(updated.kwargs["translation_key"], "bridge_late_interview")
        ids = {c.kwargs["notification_id"] for c in self.notify.async_create.call_args_list}
        self.assertEqual(len(ids), 1)
        self.receive("state", {"state": "offline"})
        self.receive("state", {"state": "online"})
        self.receive("devices", [HEALTHY], retained=True)
        self.receive("devices", [{**HEALTHY, "friendly_name": "valve-B"}])
        self.assertEqual(self.a.bridge_issue, "late_interview")
        self.registry.async_delete_issue.assert_not_called()
        self.receive("devices", [HEALTHY])
        self.assertIsNone(self.a.bridge_issue)
        self.registry.async_delete_issue.assert_called_once_with(*issue.args)
        self.notify.async_dismiss.assert_called_once_with(self.c.hass, ids.pop())
        self.assertEqual(self.changed.call_count, 3)
        self.c._publish.assert_not_called()

    def test_one_bridge_outage_issue_after_grace_cleared_on_reconnect(self):
        self.receive("state", "offline", retained=True)
        self.receive("state", "offline")
        self.delay.assert_called_once()
        self.registry.async_create_issue.assert_not_called()
        self.delay.call_args.args[2](None)
        self.receive("state", "offline")
        self.registry.async_create_issue.assert_called_once()
        issue = self.registry.async_create_issue.call_args
        self.assertEqual(issue.args[1:], ("trv_schedule", "bridge_offline"))
        self.receive("state", "online")
        self.registry.async_delete_issue.assert_called_once_with(*issue.args)
        self.c._publish.assert_not_called()

    def test_retained_snapshot_only_gives_current_status(self):
        self.receive("state", {"state": "online"}, retained=True)
        self.receive("devices", [HEALTHY], retained=True)
        self.receive("event", interview("successful"), retained=True)
        self.notify.async_create.assert_not_called()
        self.receive("devices", [UNKNOWN], retained=True)
        self.assertEqual(self.a.bridge_issue, "unsupported")
        self.receive("event", interview("successful", supported=False))
        self.assertEqual(self.a.bridge_issue, "unsupported")
        self.receive("state", "online", retained=True)
        self.receive("devices", [HEALTHY], retained=True)
        self.assertIsNotNone(self.a.bridge_issue)
        self.notify.async_dismiss.assert_not_called()

    def test_interview_failures_and_late_success_without_previous_list(self):
        self.receive("state", "online")
        self.receive("event", interview("failed"))
        self.assertEqual(self.a.bridge_issue, "interview_failed")
        self.receive("event", interview("successful", supported=True))
        self.assertEqual(self.a.bridge_issue, "late_interview")
        self.receive("devices", [{**HEALTHY, "interview_state": "IN_PROGRESS"}])
        self.assertEqual(self.a.bridge_issue, "interview_pending")
        self.receive("devices", [{**HEALTHY, "interview_state": "FAILED"}])
        self.assertEqual(self.a.bridge_issue, "interview_failed")

    def test_ignores_offline_unrelated_or_malformed_messages_and_unsubscribes(self):
        self.receive("state", {"state": "offline"})
        self.receive("devices", [UNKNOWN], retained=True)
        self.receive("state", {"state": "online"})
        self.receive("devices", [None, {}, {"friendly_name": []}, {**UNKNOWN, "friendly_name": "other"}])
        self.receive("event", interview("successful", friendly_name="other"))
        self.receive("event", {"type": "device_announce", "data": HEALTHY})
        self.receive("event", {"type": "device_interview", "data": []})
        self.receive("event", interview("started"))
        topic = "house/zigbee/bridge/devices"
        self.callbacks[topic](SimpleNamespace(topic=topic, payload="not JSON", retain=False))
        self.notify.async_create.assert_not_called()
        self.changed.assert_not_called()
        self.c.stop()
        self.assertEqual(len(self.removers), 5)
        for remove in self.removers:
            remove.assert_called_once()
