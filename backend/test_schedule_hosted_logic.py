from copy import deepcopy
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

import httpx

from backend import schedule_hosted_logic as s
from backend.schedule_hosted import ENV_ID, PRINCIPAL, ROLE_ID, RBAC_API, ACTIONS, ZONE


class LogicSchedulerTests(TestCase):
    def setUp(self):
        self.start = "2026-12-01T00:00:00"
        self.definition = s.workflow_definition(self.start)

    def test_weekday_schedule_and_dst(self):
        trigger = self.definition["triggers"]["Recurrence"]
        recurrence = trigger["recurrence"]
        self.assertEqual(recurrence["frequency"], "Week")
        self.assertEqual(recurrence["timeZone"], "Central Standard Time")
        self.assertEqual(recurrence["schedule"]["weekDays"], s.DAYS)
        self.assertEqual(recurrence["schedule"]["hours"], [10, 17])
        self.assertEqual(recurrence["schedule"]["minutes"], [0, 10])
        self.assertEqual(trigger["runtimeConfiguration"]["concurrency"]["runs"], 1)
        for date in [(2027, 1, 4), (2027, 7, 5)]:
            self.assertTrue(s.is_open(datetime(*date, 10, tzinfo=ZONE)))
            self.assertFalse(s.is_open(datetime(*date, 17, tzinfo=ZONE)))
        self.assertFalse(s.is_open(datetime(2027, 1, 9, 12, tzinfo=ZONE)))

    def test_http_identity_and_poll(self):
        actions = self.definition["actions"]
        http = actions["Read_current_status"]
        self.assertEqual(http["inputs"]["authentication"]["type"], "ManagedServiceIdentity")
        self.assertEqual(http["inputs"]["uri"], s.GET_URI)
        change = actions["Reconcile"]["actions"]["Change_state"]
        self.assertEqual(change["inputs"]["method"], "POST")
        self.assertIn(s.APP_ID, change["inputs"]["uri"])
        self.assertIn("'/start','/stop'", change["inputs"]["uri"])
        self.assertEqual(change["operationOptions"], "DisableAsyncPattern")
        verify = actions["Reconcile"]["actions"]["Verify_state"]
        self.assertEqual(verify["operationOptions"], "FailWhenLimitsReached")
        self.assertEqual(verify["actions"]["Read_new_status"]["inputs"]["uri"], s.GET_URI)
        self.assertIn("outputs", http["runtimeConfiguration"]["secureData"]["properties"])
        self.assertIn("dayOfWeek", actions["Expected_state"]["inputs"])
        self.assertIn("17", actions["Expected_state"]["inputs"])

    def test_reject_modified_schedule_or_an_added_action(self):
        for key, value in [("hours", [11, 17]), ("weekDays", ["Saturday"])]:
            mutated = deepcopy(self.definition)
            mutated["triggers"]["Recurrence"]["recurrence"]["schedule"][key] = value
            with self.assertRaises(s.ScheduleError):
                s.verify_definition(mutated, self.definition)
        mutated = deepcopy(self.definition)
        mutated["actions"]["Extra"] = {}
        with self.assertRaises(s.ScheduleError):
            s.verify_definition(mutated, self.definition)

    def test_api_never_exposes_unrelated_error_message(self):
        def mock(req):
            return httpx.Response(403, json={"error": {"code": "Denied", "message": "sensitive"}})
        with httpx.Client(base_url=s.ARM, transport=httpx.MockTransport(mock)) as client:
            with self.assertRaises(s.ScheduleError) as err:
                s.api(client, "GET", s.APP_ID, s.APP_API)
            self.assertNotIn("sensitive", str(err.exception))
            self.assertIn("Denied", str(err.exception))

    def test_install_sequence_and_success(self):
        workflow = None
        writes = []
        runtime = []
        app = {"id": s.APP_ID, "identity": {"principalId": PRINCIPAL},
               "properties": {"environmentId": ENV_ID, "workloadProfileName": "Consumption",
                   "runningStatus": "Stopped",
                   "configuration": {"ingress": {"external": True}},
                   "template": {"scale": {"minReplicas": 0}}}}
        principal = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        def response(data, status=200):
            return httpx.Response(status, json=data)
        def mock(req):
            nonlocal workflow
            import json
            path, method = req.url.path, req.method
            if method != "GET":
                writes.append((method, path))
            if path == s.APP_ID:
                self.assertEqual(method, "GET")
                return response(app)
            if path == s.ACCOUNT_ID:
                return response({}, 404)
            if path.endswith("/providers/Microsoft.Logic"):
                return response({"registrationState": "Registered", "resourceTypes": [
                    {"resourceType": "workflows", "locations": ["Spain Central"]}]})
            if path == s.WORKFLOW_ID:
                if method == "PUT":
                    data = json.loads(req.content)
                    self.assertEqual(data["properties"]["state"], "Disabled")
                    data["identity"]["principalId"] = principal
                    data["id"] = s.WORKFLOW_ID
                    workflow = data
                    return response(workflow, 201)
                return response(workflow) if workflow else response({}, 404)
            if path == ROLE_ID:
                if method == "GET":
                    return response({}, 404)
                data = json.loads(req.content)
                self.assertEqual(data["properties"]["permissions"][0]["actions"], ACTIONS)
                return response({"id": ROLE_ID, **data}, 201)
            if "/roleAssignments/" in path:
                self.assertTrue(path.startswith(s.APP_ID + "/providers/Microsoft.Authorization/roleAssignments/"))
                if method == "GET":
                    return response({}, 404)
                return response(json.loads(req.content), 201)
            if path == s.WORKFLOW_ID + "/enable":
                workflow["properties"]["state"] = "Enabled"
                return httpx.Response(200)
            if path == s.WORKFLOW_ID + "/runs":
                return response({"value": runtime})
            if path == s.TRIGGER_ID + "/run":
                runtime.append({"name": "verified-run", "properties": {"status": "Succeeded", "startTime": "2026-12-29T00:00:00Z"}})
                return httpx.Response(202)
            raise AssertionError(f"Unexpected {method} {path}")
        with httpx.Client(base_url=s.ARM, transport=httpx.MockTransport(mock)) as client:
            with patch.object(s, "now", return_value=datetime(2026, 12, 28, 23, tzinfo=ZONE)):
                s.activate(client, "spaincentral")
        self.assertEqual(writes[0], ("PUT", s.WORKFLOW_ID))
        self.assertEqual(writes[-2], ("POST", s.WORKFLOW_ID + "/enable"))
        self.assertEqual(writes[-1], ("POST", s.TRIGGER_ID + "/run"))
        self.assertFalse(any(path == s.APP_ID for _, path in writes))
