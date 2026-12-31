import io
import json
import zipfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from backend import promote_hosted as promote
from backend.hosted_observability import inspect_app
from backend.schedule_hosted import ZONE
from backend.test_upgrade_shields_hosted import base_resource, SAFETY
from backend.upgrade_shields_hosted import KEYS

OLD = "ghcr.io/liteshperumalla/argulex-cloud@sha256:" + "a"*64
NEW = "ghcr.io/liteshperumalla/argulex-cloud@sha256:" + "b"*64
RUN_ID = 12345
COMMIT = "c"*40
RECEIPT = {"repository":promote.REPO,"run_id":RUN_ID,"attempt":1,"commit":COMMIT,
           "image":NEW,"tag":f"ci-{COMMIT}-{RUN_ID}-1","platform":"linux/amd64"}
RECORD = {"previous_image":OLD,"release":RECEIPT,"prepared_at":"2026-12-30T12:00:00-06:00"}
RUN = {"id":RUN_ID,"run_attempt":1,"workflow_id":promote.WORKFLOW_ID,
       "path":promote.WORKFLOW_PATH,"repository":{"full_name":promote.REPO},
       "head_repository":{"full_name":promote.REPO},"event":"workflow_dispatch",
       "head_branch":"main","status":"completed","conclusion":"success","head_sha":COMMIT}
JOBS = {"jobs":[{"name":"publish","status":"completed","conclusion":"success","steps":[
    {"name":step,"status":"completed","conclusion":"success"} for step in promote.RUNTIME_STEPS]}]}

def archive(filename="release.json", values=RECEIPT):
    data=io.BytesIO()
    with zipfile.ZipFile(data,"w") as z:
        z.writestr(filename,json.dumps(values))
    return data.getvalue()

def state(image=OLD):
    resource=base_resource()
    container=resource["properties"]["template"]["containers"][0]
    container["image"]=image
    container["env"].extend([{"name":KEYS[0],"value":"true"},
                            {"name":KEYS[1],"value":promote.ENDPOINT}])
    resource["properties"]["runningStatus"]="Running"
    return inspect_app(resource,expected_image=image)


class ReceiptTests(TestCase):
    def test_good_manual_run_and_receipt(self):
        self.assertEqual(promote.verify_run(RUN_ID,RUN,JOBS),(1,COMMIT))
        self.assertEqual(promote.validate_receipt(promote.unpack_receipt(archive()),
                         RUN_ID,1,COMMIT),RECEIPT)

    def test_reject_nonpublish_or_wrong_source(self):
        for invalid in ({"event":"push"},{"conclusion":"failure"},{"head_branch":"dev"},
                        {"workflow_id":0},{"head_repository":{"full_name":"someone/fork"}}):
            with self.assertRaises(promote.DeploymentError):
                promote.verify_run(RUN_ID,{**RUN,**invalid},JOBS)
        with self.assertRaises(promote.DeploymentError):
            promote.verify_run(RUN_ID,RUN,{"jobs":[{"name":"publish","conclusion":"skipped"}]})

    def test_mismatched_receipt_and_unsafe_zip(self):
        for invalid in ({"image":"ghcr.io/liteshperumalla/argulex-cloud:latest"},
                        {"attempt":2},{"commit":"d"*40},{"platform":"linux/arm64"}):
            with self.assertRaises(promote.DeploymentError):
                promote.validate_receipt({**RECEIPT,**invalid},RUN_ID,1,COMMIT)
        with self.assertRaises(promote.DeploymentError):
            promote.unpack_receipt(archive("../release.json"))

    def test_candidate_from_read_only_github(self):
        artifacts={"artifacts":[{"name":f"argulex-release-{RUN_ID}-1",
                     "id":345,"expired":False,"size_in_bytes":256}]}
        with patch.object(promote,"gh_json",side_effect=[RUN,JOBS,artifacts]),patch.object(
            promote,"github",return_value=archive()) as fetch:
            self.assertEqual(promote.candidate(RUN_ID),RECEIPT)
            fetch.assert_called_once()
        artifacts["artifacts"][0]["expired"]=True
        with patch.object(promote,"gh_json",side_effect=[RUN,JOBS,artifacts]),patch.object(
            promote,"github") as fetch:
            with self.assertRaises(promote.DeploymentError):
                promote.candidate(RUN_ID)
            fetch.assert_not_called()


class PromotionTests(TestCase):
    def test_preserve_environment_and_record_no_overwrite(self):
        before=state()
        self.assertEqual(promote.target_state(before,OLD,NEW),{**before,"image":NEW})
        for key in (*promote.COSMOS,*KEYS):
            bad=deepcopy(before)
            bad["values"].pop(key)
            with self.assertRaises(promote.DeploymentError):
                promote.target_state(bad,OLD,NEW)
        with TemporaryDirectory() as temp:
            path=promote.write_record(RECORD,Path(temp))
            self.assertEqual(json.loads(path.read_text()),RECORD)
            with self.assertRaises(promote.DeploymentError):
                promote.write_record(RECORD,Path(temp))

    def test_dry_run_and_outside_window_no_writes(self):
        client=MagicMock()
        with patch.object(promote,"audit",return_value=(state(),"Enabled",{})),patch.object(
            promote,"get_resource",return_value=SAFETY),patch.object(promote,"verify_role"),patch.object(
            promote,"live_smoke") as smoke,patch.object(promote,"write_record") as record,patch.object(
            promote,"apply_verified_state") as apply:
            promote.promote(client,RECORD)
            smoke.assert_not_called()
            record.assert_not_called()
            apply.assert_not_called()
        with patch.object(promote,"now",return_value=datetime(2027,1,9,12,tzinfo=ZONE)):
            with self.assertRaises(promote.DeploymentError):
                promote.promote(client,RECORD,apply=True)
        self.assertEqual(client.mock_calls,[])

    def test_apply_checks_then_records_and_refuses_drift(self):
        before=state()
        for drift in (False,True):
            later={**before,"revision":"unexpected"} if drift else before
            with patch.object(promote,"now",return_value=datetime(2026,12,30,12,tzinfo=ZONE)),patch.object(
                promote,"audit",side_effect=[(before,"Enabled",{}),(later,"Enabled",{})]),patch.object(
                promote,"get_resource",return_value=SAFETY),patch.object(promote,"verify_role"),patch.object(
                promote,"live_smoke") as smoke,patch.object(promote,"write_record") as record,patch.object(
                promote,"apply_verified_state") as apply:
                if drift:
                    with self.assertRaises(promote.DeploymentError):
                        promote.promote(MagicMock(),RECORD,apply=True)
                    apply.assert_not_called()
                    record.assert_not_called()
                else:
                    promote.promote(MagicMock(),RECORD,apply=True)
                    apply.assert_called_once()
                    record.assert_called_once_with(RECORD)
                smoke.assert_called_once_with(promote.ENDPOINT)

    def test_rollback_does_not_need_safety_endpoint_or_new_record(self):
        current=state(NEW)
        with patch.object(promote,"now",return_value=datetime(2026,12,30,12,tzinfo=ZONE)),patch.object(
            promote,"audit",return_value=(current,"Enabled",{})),patch.object(
            promote,"get_resource") as resource,patch.object(promote,"live_smoke") as smoke,patch.object(
            promote,"write_record") as record,patch.object(promote,"apply_verified_state") as apply:
            promote.promote(MagicMock(),RECORD,apply=True,rollback=True)
        resource.assert_not_called()
        smoke.assert_not_called()
        record.assert_not_called()
        self.assertEqual(apply.call_args.args[2]["image"],OLD)
        self.assertEqual(apply.call_args.args[2]["values"],current["values"])
