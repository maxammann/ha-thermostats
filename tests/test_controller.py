"""Tests for the parts that decide whether the radiator may heat."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "trv_schedule"))

from controller import RoomController  # noqa: E402
from schedule import DAYS, encode_day, matches_reported_day, parse_day, parse_week, temperature_at  # noqa: E402
from valve import ValveLimits, ValveSettings  # noqa: E402

T0 = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)


class ScheduleTests(unittest.TestCase):
    def test_sonoff_wire_format_and_active_temperature(self):
        day = parse_day([
            {"at": "00:00", "temperature": 16},
            {"at": "09:00", "temperature": 20},
            {"at": "11:00", "temperature": 16},
        ])
        self.assertEqual(encode_day(day), "00:00/16 09:00/20 11:00/16")
        self.assertTrue(matches_reported_day(day, "00:00/16 09:00/20 11:00/16 11:00/16 11:00/16 11:00/16"))
        self.assertFalse(matches_reported_day(day, "00:00/18 09:00/20 11:00/16"))
        self.assertFalse(matches_reported_day(day, "00:00/16 09:00/20 11:00/16 18:00/20"))
        week = parse_week({name: [
            {"at": "00:00", "temperature": 16},
            {"at": "09:00", "temperature": 20},
        ] for name in DAYS})
        self.assertEqual(temperature_at(week, T0), 16)
        self.assertEqual(temperature_at(week, T0.replace(hour=10)), 20)

    def test_rejects_unrepresentable_schedule(self):
        with self.assertRaises(ValueError):
            parse_day([{"at": f"{hour:02}:00", "temperature": 20} for hour in range(7)])
        with self.assertRaises(ValueError):
            parse_day([{"at": "09:00", "temperature": 20}])
        with self.assertRaises(ValueError):
            parse_day([{"at": "00:00", "temperature": 20.25}])


class ControllerTests(unittest.TestCase):
    def test_status_reason_follows_policy_priority_and_deadline(self):
        room = RoomController(manual_until=T0 + timedelta(hours=1))
        self.assertEqual(room.status_reason(T0), "waiting")
        room.observe({"system_mode": "heat"}, T0)
        self.assertEqual(room.status_reason(T0), "manual")
        self.assertEqual(room.status_reason(T0 + timedelta(hours=1)), "schedule")
        room.set_flags(vacation=False, paused=True, fallback_temperature=16)
        self.assertEqual(room.status_reason(T0), "paused")
        room.set_flags(vacation=True, paused=True, fallback_temperature=16)
        self.assertEqual(room.status_reason(T0), "vacation")
        room.set_flags(vacation=False, paused=False, fallback_temperature=16)
        self.assertEqual(room.status_reason(T0 + timedelta(hours=1)), "schedule")

    def test_physical_button_defaults_to_three_hours(self):
        room = RoomController()
        room.observe({"system_mode": "auto", "occupied_heating_setpoint": 16}, T0)
        self.assertEqual(room.reconcile(T0), [])
        press = T0 + timedelta(seconds=1)
        deadline = press + timedelta(hours=3)
        room.observe({"system_mode": "heat", "occupied_heating_setpoint": 22}, press)
        self.assertEqual(room.manual_until, deadline)
        self.assertEqual(room.reconcile(press + timedelta(hours=1)), [])
        self.assertEqual(room.reconcile(deadline - timedelta(seconds=1)), [])
        self.assertEqual(room.reconcile(deadline)[0].payload, {"system_mode": "auto"})
        room.observe({"system_mode": "auto"}, deadline + timedelta(seconds=1))
        self.assertIsNone(room.manual_until)

    def test_second_press_resumes_schedule_immediately(self):
        room = RoomController()
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0 + timedelta(seconds=1))
        room.observe({"system_mode": "auto"}, T0 + timedelta(minutes=3))
        self.assertIsNone(room.manual_until)
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=3)), [])

    def test_partial_and_repeated_reports_do_not_extend_configured_hour(self):
        room = RoomController(manual_minutes=60)
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0)
        room.observe({"occupied_heating_setpoint": 23}, T0 + timedelta(minutes=30))
        room.observe({"system_mode": "heat"}, T0 + timedelta(minutes=59))
        self.assertEqual(room.manual_until, T0 + timedelta(hours=1))
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=59, seconds=59)), [])
        self.assertEqual(room.reconcile(T0 + timedelta(hours=1))[0].payload,
                         {"system_mode": "auto"})
        self.assertIsNone(room.manual_until)
        # A missed Auto command must be retried without another button press.
        self.assertEqual(room.reconcile(T0 + timedelta(hours=1, seconds=10)), [])
        self.assertEqual(room.reconcile(T0 + timedelta(hours=1, seconds=30))[0].payload,
                         {"system_mode": "auto"})

    def test_off_during_manual_does_not_force_heat_again(self):
        room = RoomController()
        room.observe({"system_mode": "auto"}, T0)
        room.observe({"system_mode": "heat"}, T0)
        room.observe({"system_mode": "off"}, T0 + timedelta(minutes=1))
        self.assertIsNone(room.manual_until)
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=1))[0].payload,
                         {"system_mode": "auto"})

    def test_no_blind_heat_on_restart_before_first_mode_report(self):
        deadline = T0 + timedelta(minutes=30)
        room = RoomController(manual_until=deadline)
        room.observe({"occupied_heating_setpoint": 16}, T0)
        self.assertEqual(room.reconcile(T0), [])
        self.assertEqual(room.manual_until, deadline)
        room.observe({"system_mode": "auto"}, T0 + timedelta(minutes=1))
        self.assertIsNone(room.manual_until)
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=1)), [])

        silent = RoomController(manual_until=deadline)
        self.assertEqual(silent.reconcile(deadline)[0].payload, {"system_mode": "auto"})

    def test_cancelled_hold_and_delayed_echo_do_not_start_a_manual_override(self):
        for vacation in (True, False):
            with self.subTest(vacation=vacation):
                room = RoomController()
                room.observe({"system_mode": "auto", "occupied_heating_setpoint": 20}, T0)
                room.set_flags(vacation=vacation, paused=not vacation, fallback_temperature=20)
                self.assertEqual(room.reconcile(T0)[0].payload["system_mode"], "heat")
                room.set_flags(vacation=False, paused=False, fallback_temperature=20)
                self.assertEqual(room.reconcile(T0 + timedelta(seconds=5))[0].payload,
                                 {"system_mode": "auto"})
                late = T0 + timedelta(seconds=30)
                room.observe({"system_mode": "heat"}, late)
                self.assertIsNone(room.manual_until)
                self.assertEqual(room.reconcile(late)[0].payload, {"system_mode": "auto"})
                room.observe({"system_mode": "auto"}, late + timedelta(seconds=1))
                press = late + timedelta(seconds=2)
                room.observe({"system_mode": "heat"}, press)
                self.assertEqual(room.manual_until, press + timedelta(hours=3))

    def test_own_vacation_command_is_not_a_button_press(self):
        room = RoomController()
        room.observe({"system_mode": "auto", "occupied_heating_setpoint": 20}, T0)
        room.set_flags(vacation=True, paused=False, fallback_temperature=20)
        self.assertEqual(room.reconcile(T0)[0].payload,
                         {"system_mode": "heat", "occupied_heating_setpoint": 16.0})
        room.observe({"system_mode": "heat", "occupied_heating_setpoint": 16}, T0 + timedelta(seconds=1))
        self.assertIsNone(room.manual_until)
        room.set_flags(vacation=False, paused=False, fallback_temperature=20)
        self.assertEqual(room.reconcile(T0 + timedelta(seconds=2))[0].payload,
                         {"system_mode": "auto"})

    def test_pause_freezes_reported_target(self):
        room = RoomController()
        room.observe({"system_mode": "auto", "occupied_heating_setpoint": 20}, T0)
        room.set_flags(vacation=False, paused=True, fallback_temperature=16)
        self.assertEqual(room.reconcile(T0)[0].payload, {"system_mode": "heat"})
        room.observe({"system_mode": "heat"}, T0 + timedelta(seconds=1))
        room.set_flags(vacation=False, paused=False, fallback_temperature=16)
        self.assertEqual(room.reconcile(T0 + timedelta(seconds=2))[0].payload,
                         {"system_mode": "auto"})

    def test_restart_does_not_invent_a_press(self):
        room = RoomController()
        room.observe({"system_mode": "heat", "occupied_heating_setpoint": 21}, T0)
        self.assertIsNone(room.manual_until)
        self.assertEqual(room.reconcile(T0)[0].payload, {"system_mode": "auto"})

    def test_unknown_valve_receives_auto_with_bounded_retries(self):
        room = RoomController()
        self.assertEqual(room.status_reason(T0), "waiting")
        self.assertEqual(room.reconcile(T0)[0].payload, {"system_mode": "auto"})
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=4)), [])
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=5, seconds=1))[0].payload,
                         {"system_mode": "auto"})
        room.observe({"system_mode": "auto"}, T0 + timedelta(minutes=5, seconds=2))
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=5, seconds=2)), [])

    def test_restored_manual_deadline_survives_restart(self):
        room = RoomController(manual_until=T0 + timedelta(minutes=30))
        room.observe({"system_mode": "heat", "occupied_heating_setpoint": 21}, T0)
        self.assertEqual(room.reconcile(T0), [])
        self.assertEqual(room.reconcile(T0 + timedelta(minutes=31))[0].payload,
                         {"system_mode": "auto"})


class ValveLimitsTests(unittest.TestCase):
    def test_full_range_and_nonzero_minimum(self):
        self.assertEqual(
            ValveLimits.from_config(None).mqtt_payload(),
            {"valve_opening_degree": 100, "valve_closing_degree": 100},
        )
        self.assertEqual(
            ValveLimits.from_config({"minimum_open_percent": 0, "maximum_open_percent": 100}).mqtt_payload(),
            {"valve_opening_degree": 100, "valve_closing_degree": 100},
        )
        self.assertEqual(
            ValveLimits.from_config({"minimum_open_percent": 10, "maximum_open_percent": 80}).mqtt_payload(),
            {"valve_opening_degree": 80, "valve_closing_degree": 90},
        )

    def test_rejects_invalid_limits(self):
        for config in (
            {"minimum_open_percent": -1},
            {"maximum_open_percent": 101},
            {"minimum_open_percent": 80, "maximum_open_percent": 50},
            {"minimum_open_percent": True},
            {"maximum_open_percent": 50.5},
            {"other": 10},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                ValveLimits.from_config(config)


class ValveSettingsTests(unittest.TestCase):
    def test_default_disables_adaptive_before_applying_limits(self):
        settings = ValveSettings.from_config({"valve_limits": {
            "minimum_open_percent": 10,
            "maximum_open_percent": 80,
        }})
        self.assertEqual(settings.mqtt_payloads(), (
            {"smart_temperature_control": False},
            {"valve_opening_degree": 80, "valve_closing_degree": 90},
        ))

    def test_adaptive_skips_manual_limits(self):
        settings = ValveSettings.from_config({
            "smart_adaptive": True,
            "valve_limits": {"minimum_open_percent": 0, "maximum_open_percent": 100},
        })
        self.assertEqual(settings.mqtt_payloads(), (
            {"smart_temperature_control": True},
        ))

    def test_room_can_override_global_adaptive_default(self):
        global_config = {"smart_adaptive": False}
        self.assertTrue(ValveSettings.from_config(
            global_config, {"smart_adaptive": True}
        ).smart_adaptive)
        self.assertFalse(ValveSettings.from_config(
            {"smart_adaptive": True}, {"smart_adaptive": False}
        ).smart_adaptive)

    def test_rejects_nondefault_limits_with_adaptive(self):
        for limits in (
            {"minimum_open_percent": 10},
            {"maximum_open_percent": 80},
        ):
            with self.subTest(limits=limits), self.assertRaisesRegex(
                ValueError, "cannot be combined"
            ):
                ValveSettings.from_config(
                    {"valve_limits": limits}, {"smart_adaptive": True}
                )

    def test_rejects_nonboolean_adaptive_setting(self):
        with self.assertRaisesRegex(ValueError, "must be true or false"):
            ValveSettings.from_config({"smart_adaptive": "true"})


if __name__ == "__main__":
    unittest.main()
