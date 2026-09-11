import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "infrastructure" / "panther-auto-stop-scheduler.yaml"
INSTANCE_ID = "i-0063b5f53f3925bb5"


class AutoStopSchedulerContractTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text(encoding="utf-8")

    def test_schedule_is_weekday_1530_india_time(self):
        self.assertIn("Name: PantherAutoStopWeekdays", self.template)
        self.assertIn("ScheduleExpression: 'cron(30 15 ? * MON-FRI *)'", self.template)
        self.assertIn("ScheduleExpressionTimezone: Asia/Kolkata", self.template)
        self.assertIn("Mode: 'OFF'", self.template)
        self.assertIn(f"Default: {INSTANCE_ID}", self.template)

    def test_scheduler_role_is_restricted_to_stop_one_instance(self):
        self.assertIn("Service: scheduler.amazonaws.com", self.template)
        self.assertIn("Action: ec2:StopInstances", self.template)
        self.assertIn(":instance/${InstanceId}", self.template)
        self.assertNotIn("Action: ec2:*", self.template)

    def test_target_invokes_ec2_stop_instances(self):
        self.assertIn("scheduler:::aws-sdk:ec2:stopInstances", self.template)
        self.assertIn('Input: !Sub \'{"InstanceIds":["${InstanceId}"]}\'', self.template)


if __name__ == "__main__":
    unittest.main()
