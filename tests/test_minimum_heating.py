"""Verify the weekly plan sent to the TRV, including day and week boundaries."""

from datetime import datetime
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "trv_schedule"))

from schedule import (  # noqa: E402
    DAYS, ScheduleCapacityError, encode_day, parse_week, serialize_week, temperature_at,
)


def day(*entries):
    return [{"at": at, "temperature": temperature} for at, temperature in entries]


class MinimumHeatingTest(unittest.TestCase):
    def setUp(self):
        self.raw = {name: day(("00:00", 16)) for name in DAYS}

    def test_short_rise_moves_setback_and_status_together(self):
        self.raw["monday"] = day(("00:00", 16), ("08:17", 20.5), ("08:45", 16))
        week = parse_week(self.raw)
        self.assertEqual(encode_day(week["monday"]), "00:00/16 08:17/20.5 09:17/16")
        self.assertEqual(temperature_at(week, datetime(2026, 12, 7, 9, 16)), 20.5)
        self.assertEqual(temperature_at(week, datetime(2026, 12, 7, 9, 17)), 16)
        self.assertEqual(self.raw["monday"][-1]["at"], "08:45")
        self.assertEqual(parse_week(serialize_week(week)), week)

    def test_exact_hour_longer_period_and_short_setback_are_unchanged(self):
        self.raw["saturday"] = day(
            ("00:00", 16), ("09:00", 20), ("11:00", 16),
            ("11:15", 19), ("20:30", 20), ("21:30", 16),
        )
        self.assertEqual(serialize_week(parse_week(self.raw)), self.raw)

    def test_higher_target_starts_immediately_and_gets_a_full_hour(self):
        self.raw["tuesday"] = day(
            ("00:00", 16), ("17:00", 19), ("17:20", 21),
            ("17:45", 18), ("18:10", 16), ("19:00", 20),
        )
        week = parse_week(self.raw)
        self.assertEqual(encode_day(week["tuesday"]), "00:00/16 17:00/19 17:20/21 18:20/16 19:00/20")

    def test_sunday_rise_extends_into_monday_without_restarting_at_midnight(self):
        self.raw["sunday"] = day(("00:00", 16), ("23:40", 21))
        self.raw["monday"] = day(("00:00", 21), ("00:05", 16), ("08:00", 19))
        week = parse_week(self.raw)
        self.assertEqual(encode_day(week["monday"]), "00:00/21 00:40/16 08:00/19")
        self.assertEqual(parse_week(serialize_week(week)), week)

    def test_midnight_rise_is_measured_against_previous_day(self):
        self.raw["friday"] = day(("00:00", 19), ("00:15", 16))
        self.assertEqual(encode_day(parse_week(self.raw)["friday"]), "00:00/19 01:00/16")

    def test_extension_cannot_displace_a_seventh_transition(self):
        self.raw["friday"] = day(("00:00", 16), ("23:30", 20))
        self.raw["saturday"] = day(
            ("00:00", 16), ("08:00", 20), ("10:00", 16),
            ("12:00", 19), ("14:00", 16), ("18:00", 20),
        )
        with self.assertRaisesRegex(ScheduleCapacityError, "saturday"):
            parse_week(self.raw)
