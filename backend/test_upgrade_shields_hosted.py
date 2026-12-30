from copy import deepcopy
from unittest import TestCase
from unittest.mock import MagicMock, patch
from datetime import datetime
from fastapi import HTTPException

from backend import upgrade_shields_hosted as s
from backend import hosted_observability as monitor
from backend.test_hosted_observability import stateful_resource
from backend.schedule_hosted import ZONE

NEW_IMAGE="ghcr.io/liteshperumalla/argulex-cloud@sha256:"+"b"*64
ENDPOINT="https://argulex-content-safety.cognitiveservices.azure.com"
SAFETY={"id":s.SAFETY_ID,"kind":"ContentSafety","sku":{"name":"F0"},"location":"Sweden Central",
        "properties":{"endpoint":ENDPOINT+"/","provisioningState":"Succeeded"}}

def base_resource():
    r=stateful_resource(True)
    c=r["properties"]["template"]["containers"][0]
    c["image"]=s.BASE_IMAGE
    c["env"].extend({"name":k,"value":v} for k,v in s.COSMOS.items())
    return r

class ShieldUpgradeTests(TestCase):
    def test_free_tier_and_region(self):
        self.assertEqual(s.validate_safety(SAFETY),(ENDPOINT,"swedencentral"))
        for changes in ({"sku":{"name":"S0"}},{"location":"Spain Central"},{"kind":"OpenAI"}):
            with self.assertRaises(s.DeploymentError):
                s.validate_safety({**SAFETY,**changes})

    def test_spain_opt_in_does_not_weaken_other_checks(self):
        spain = {**SAFETY, "location": "Spain Central"}
        self.assertEqual(
            s.validate_safety(spain, allow_tested_spaincentral=True),
            (ENDPOINT, "spaincentral"),
        )
        for changes in (
            {"id": s.SAFETY_ID + "-other"},
            {"sku": {"name":"S0"}},
            {"kind":"OpenAI"},
            {"location":"Germany West Central"},
            {"properties":{"endpoint":ENDPOINT,"provisioningState":"Failed"}},
            {"properties":{"endpoint":"https://other.cognitiveservices.azure.com","provisioningState":"Succeeded"}},
        ):
            with self.assertRaises(s.DeploymentError):
                s.validate_safety({**spain, **changes}, allow_tested_spaincentral=True)

    def test_spain_dry_run_has_no_data_plane_calls(self):
        state=monitor.inspect_app(base_resource(),expected_image=s.BASE_IMAGE)
        spain={**SAFETY,"location":"spaincentral"}
        with patch.object(s,"get_resource",side_effect=[base_resource(),spain]), patch.object(
            s,"audit",return_value=(state,"Enabled",{})),patch.object(s,"verify_role") as role,patch.object(
            s,"live_smoke") as smoke,patch.object(s,"apply_verified_state") as update:
            s.upgrade(MagicMock(),NEW_IMAGE,allow_tested_spaincentral=True)
        role.assert_called_once()
        smoke.assert_not_called()
        update.assert_not_called()

    def test_spain_apply_requires_successful_live_smoke(self):
        state={**monitor.inspect_app(base_resource(),expected_image=s.BASE_IMAGE),"status":"Running"}
        spain={**SAFETY,"location":"spaincentral"}
        for failure in (HTTPException(503,"Unavailable"),s.DeploymentError("Attack missed"),None):
            with patch.object(s,"get_resource",side_effect=[base_resource(),spain]), patch.object(
                s,"audit",return_value=(state,"Enabled",{})),patch.object(s,"verify_role") as role,patch.object(
                s,"live_smoke",side_effect=failure) as smoke,patch.object(s,"apply_verified_state") as update,patch.object(
                s,"now",return_value=datetime(2026,12,30,12,tzinfo=ZONE)):
                if failure:
                    with self.assertRaises(type(failure)):
                        s.upgrade(MagicMock(),NEW_IMAGE,apply=True,allow_tested_spaincentral=True)
                    update.assert_not_called()
                else:
                    s.upgrade(MagicMock(),NEW_IMAGE,apply=True,allow_tested_spaincentral=True)
                    update.assert_called_once()
                role.assert_called_once()
                smoke.assert_called_once_with(ENDPOINT)

    def test_preserve_cosmos_and_rollback(self):
        state=monitor.inspect_app(base_resource(),expected_image=s.BASE_IMAGE)
        target=s.target_state(state,NEW_IMAGE,ENDPOINT)
        self.assertEqual(target["values"],{**state["values"],s.KEYS[0]:"true",s.KEYS[1]:ENDPOINT})
        self.assertEqual(s.target_state(target,NEW_IMAGE,ENDPOINT,True),state)
        state["values"].pop("ARGULEX_COSMOS_ENABLED")
        with self.assertRaises(s.DeploymentError):
            s.target_state(state,NEW_IMAGE,ENDPOINT)

    def test_role_scope_verification(self):
        client=MagicMock()
        p={"principalId":s.PRINCIPAL,"scope":s.SAFETY_ID,"roleDefinitionId":"/roles/"+s.ROLE}
        client.get.return_value.status_code=200
        client.get.return_value.json.return_value={"value":[{"properties":p}]}
        s.verify_role(client)
        p["scope"]="other"
        with self.assertRaises(s.DeploymentError):
            s.verify_role(client)

    def test_dry_run_never_writes_or_calls_safety(self):
        state=monitor.inspect_app(base_resource(),expected_image=s.BASE_IMAGE)
        with patch.object(s,"get_resource",side_effect=[base_resource(),SAFETY]), patch.object(
            s,"audit",return_value=(state,"Enabled",{})),patch.object(s,"verify_role"),patch.object(
            s,"live_smoke") as smoke,patch.object(s,"apply_verified_state") as update:
            s.upgrade(MagicMock(),NEW_IMAGE)
        smoke.assert_not_called()
        update.assert_not_called()

    def test_refuse_outside_window(self):
        c=MagicMock()
        with patch.object(s,"now",return_value=datetime(2027,1,9,12,tzinfo=ZONE)):
            with self.assertRaises(s.DeploymentError):
                s.upgrade(c,NEW_IMAGE,apply=True)
        self.assertEqual(c.mock_calls,[])
