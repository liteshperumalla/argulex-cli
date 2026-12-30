from unittest import TestCase
from unittest.mock import MagicMock, patch
from datetime import datetime
from backend import hosted_observability as monitor
from backend import upgrade_cosmos_hosted as upgrade
from backend.test_hosted_observability import stateful_resource, MONITOR_CONNECTION
from backend.schedule_hosted import ZONE

NEW_IMAGE = "ghcr.io/liteshperumalla/argulex-cloud@sha256:" + "b"*64

class UpgradeTests(TestCase):
    def test_upgrade_and_rollback_preserve_settings(self):
        state = monitor.inspect_app(stateful_resource(True))
        target = upgrade.target_state(state, NEW_IMAGE, False)
        self.assertEqual(target["image"], NEW_IMAGE)
        self.assertEqual(target["values"], {**state["values"], **upgrade.COSMOS})
        payload = monitor.changed_payload(target, "ghp_test_token", enable=True, monitor_connection=MONITOR_CONNECTION)
        self.assertEqual(payload["properties"]["template"]["containers"][0]["image"], NEW_IMAGE)
        self.assertEqual(payload["properties"]["template"]["scale"]["minReplicas"], 0)
        self.assertEqual(payload["properties"]["template"]["scale"]["maxReplicas"], 1)
        self.assertEqual(payload["identity"], {"type": "SystemAssigned"})
        self.assertEqual(upgrade.target_state(target, NEW_IMAGE, True), state)

    def test_wrong_image_and_telemetry_refused(self):
        for image in ("ghcr.io/liteshperumalla/argulex-cloud:v0.2.0", "ghcr.io/other/argulex-cloud@sha256:" + "b"*64, upgrade.IMAGE):
            with self.assertRaises(upgrade.DeploymentError):
                upgrade.target_state(monitor.inspect_app(stateful_resource(True)), image, False)
        with self.assertRaises(upgrade.DeploymentError):
            upgrade.target_state(monitor.inspect_app(stateful_resource(False)), NEW_IMAGE, False)

    def test_guarded_deployment(self):
        client = MagicMock()
        with patch.object(upgrade, "now", return_value=datetime(2027,1,9,12,tzinfo=ZONE)):
            with self.assertRaises(upgrade.DeploymentError):
                upgrade.upgrade(client, NEW_IMAGE, apply=True)
        self.assertEqual(client.mock_calls, [])

    def test_new_release_auditable_and_idempotent(self):
        resource=stateful_resource(True)
        resource["properties"]["template"]["containers"][0]["image"] = NEW_IMAGE
        resource["properties"]["template"]["containers"][0]["env"].extend(
            {"name":k,"value":v} for k,v in upgrade.COSMOS.items())
        with self.assertRaises(upgrade.DeploymentError):
            monitor.inspect_app(resource)
        target = monitor.inspect_app(resource, expected_image=NEW_IMAGE)
        self.assertEqual(target, upgrade.target_state(target, NEW_IMAGE, False))

    def test_dry_run_no_writes(self):
        resource=stateful_resource(True)
        state=monitor.inspect_app(resource)
        with patch.object(upgrade, "get_resource", return_value=resource), patch.object(
            upgrade,"audit",return_value=(state,"Enabled",{})), patch.object(upgrade,"arm_request") as write:
            upgrade.upgrade(MagicMock(),NEW_IMAGE)
        write.assert_not_called()
