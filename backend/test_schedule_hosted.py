from datetime import datetime, timezone
from unittest import TestCase

import httpx

from backend import schedule_hosted as s


class WeekdayScheduleTests(TestCase):
    def test_hours(self):
        for day in range(4, 11):  # Monday through Sunday in January 2027.
            for hour in (0, 9, 10, 16, 17, 23):
                expected = day < 9 and hour in (10, 16)
                self.assertEqual(s.is_open(datetime(2027, 1, day, hour, tzinfo=s.ZONE)), expected)

    def test_friday_evening_rolls_to_monday(self):
        friday = datetime(2027, 1, 8, 18, tzinfo=s.ZONE)
        self.assertEqual(s.next_run(10, friday), datetime(2027, 1, 11, 10, tzinfo=s.ZONE))

    def test_spring_dst(self):
        friday = datetime(2027, 3, 12, 18, tzinfo=s.ZONE)
        monday = s.next_run(10, friday)
        self.assertEqual(monday.astimezone(timezone.utc).hour, 15)
        self.assertEqual(s.next_run(17, friday).astimezone(timezone.utc).hour, 22)

    def test_fall_dst(self):
        friday = datetime(2027, 11, 5, 18, tzinfo=s.ZONE)
        self.assertEqual(s.next_run(10, friday).astimezone(timezone.utc).hour, 16)
        self.assertEqual(s.next_run(17, friday).astimezone(timezone.utc).hour, 23)

    def test_payload_and_validation(self):
        moment = datetime(2027, 1, 8, 18, tzinfo=s.ZONE)
        payload = s.schedule_payload("ArguLexWeekdayStart", 10, moment)
        p = payload["properties"]
        self.assertEqual(p["timeZone"], "America/Chicago")
        self.assertEqual(p["frequency"], "Week")
        self.assertEqual(p["advancedSchedule"]["weekDays"], s.DAYS)
        p.update({"nextRun": p["startTime"], "isEnabled": True})
        self.assertEqual(s.verify_schedule(payload, 10).hour, 10)
        p["advancedSchedule"] = {"weekDays": ["Saturday"]}
        with self.assertRaises(s.ScheduleError):
            s.verify_schedule(payload, 10)

    def test_near_boundary(self):
        with self.assertRaises(s.ScheduleError):
            s.schedule_payload("ArguLexWeekdayStop", 17, datetime(2027, 1, 4, 16, 58, tzinfo=s.ZONE))

    def test_permission_and_runbook(self):
        self.assertEqual(set(s.ACTIONS), {"Microsoft.App/containerApps/read",
            "Microsoft.App/containerApps/start/action", "Microsoft.App/containerApps/stop/action"})
        content = s.runbook_content()
        self.assertIn(s.APP_ID, content)
        self.assertIn(s.APP_API, content)
        self.assertIn("Central Standard Time", content)
        self.assertNotIn("Write-Output $token", content)

    def test_arm_request_path_and_error(self):
        def handler(req):
            self.assertEqual(req.url.host, "management.azure.com")
            self.assertEqual(req.url.params["api-version"], s.APP_API)
            return httpx.Response(400, json={"error":{"code":"ExampleError","message":"sensitive"}})
        with httpx.Client(base_url=s.ARM, transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(s.ScheduleError, "ExampleError"):
                s.request(client, "GET", s.APP_ID, s.APP_API)
            with self.assertRaises(s.ScheduleError):
                s.request(client, "GET", "//elsewhere.example")

    def test_student_regions(self):
        self.assertIn("northeurope", s.STUDENT_REGIONS)
        self.assertNotIn("germanywestcentral", s.STUDENT_REGIONS)
        self.assertNotIn("spaincentral", s.STUDENT_REGIONS)

    def test_account_error_root_shape_and_request_id(self):
        def handler(req):
            return httpx.Response(400, json={"Code": "BadRequest",
                "Message": "Region not available for this subscription."},
                headers={"x-ms-request-id": "test-request-id"})
        with httpx.Client(base_url=s.ARM, transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(s.ScheduleError, "Region not available.*test-request-id"):
                s.request(client, "PUT", s.ACCOUNT_ID)

    def test_other_resource_error_does_not_leak_message(self):
        def handler(req):
            return httpx.Response(400, json={"error":{"code":"ExampleError","message":"sensitive"}})
        with httpx.Client(base_url=s.ARM, transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(s.ScheduleError) as error:
                s.request(client, "GET", s.APP_ID, s.APP_API)
            self.assertIn("ExampleError", str(error.exception))
            self.assertNotIn("sensitive", str(error.exception))
