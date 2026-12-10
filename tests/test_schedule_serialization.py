"""The planner must round-trip YAML schedules without changing odd minute slots."""

import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).parents[1] / "custom_components/trv_schedule/schedule.py"
spec = importlib.util.spec_from_file_location("trv_schedule_pure_schedule", path)
schedule = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = schedule
spec.loader.exec_module(schedule)


class ScheduleSerializationTest(unittest.TestCase):
    def test_round_trip_and_limit(self):
        raw = {day: [
            {"at": "00:00", "temperature": 16},
            {"at": "08:15", "temperature": 20.5},
            {"at": "11:30", "temperature": 16},
        ] for day in schedule.DAYS}
        parsed = schedule.parse_week(raw)
        self.assertEqual(schedule.parse_week(schedule.serialize_week(parsed)), parsed)
        self.assertEqual(schedule.serialize_week(parsed)["monday"][1]["at"], "08:15")
        raw["monday"].extend({"at": f"{hour:02d}:00", "temperature": 17} for hour in (12, 13, 14, 15))
        with self.assertRaisesRegex(ValueError, "1–6"):
            schedule.parse_week(raw)


if __name__ == "__main__":
    unittest.main()
