from copy import deepcopy
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch, MagicMock

from backend import hosted_observability as s
from backend.deploy_hosted import deployment_payload
from backend.activate_hosted import activation_payload
from backend.schedule_hosted import ZONE


MONITOR_CONNECTION = "InstrumentationKey=11111111-1111-1111-1111-111111111111;IngestionEndpoint=https://spaincentral-0.in.applicationinsights.azure.com/"

def stateful_resource(enabled=False):
    values = {"ARGULEX_HOSTED_MODE": "true", "ARGULEX_AUTH_ENABLED": "true",
              "ARGULEX_HOSTED_ORIGIN": s.ORIGIN, "ENTRA_REDIRECT_URI": s.ORIGIN + "/auth/callback",
              "ARGULEX_VECTOR_SEARCH": "azure", "ARGULEX_KEYWORD_SEARCH": "azure",
              "ARGULEX_CORPUS_RELEASE": "/app/backend/corpora/us-appellate-v4-azure",
              "ARGULEX_KEY_VAULT_AUTH": "managed", "AZURE_KEY_VAULT_URL": s.VAULT,
              "ARGULEX_KEY_VAULT_SECRETS": ",".join(s.VAULT_ENV),
              s.TELEMETRY_FLAG: "false"}
    state = {"name": "argulex", "values": values, "tags":{"pilot":"true"}}
    payload = s.changed_payload(state, "ghp_fake_test_registry", enable=enabled, monitor_connection=MONITOR_CONNECTION)
    payload["id"] = s.APP_ID
    payload["identity"]["principalId"] = s.PRINCIPAL
    payload["properties"].update({"runningStatus": "Stopped", "latestRevisionName": "argulex--test"})
    for item in payload["properties"]["configuration"]["secrets"]:
        item.pop("value", None)
    return payload


class HostedObservabilityTests(TestCase):
    def test_maintenance_window(self):
        for hour, minute, expected in [(9,59,False),(10,0,False),(10,15,True),
                                       (16,44,True),(16,45,False),(17,0,False)]:
            self.assertEqual(s.in_maintenance_window(datetime(2027,1,4,hour,minute,tzinfo=ZONE)), expected)
        self.assertFalse(s.in_maintenance_window(datetime(2027,1,9,12,tzinfo=ZONE)))
        self.assertTrue(s.in_maintenance_window(datetime(2027,7,5,16,tzinfo=timezone.utc)))

    def test_inspect_disabled_and_enabled(self):
        self.assertFalse(s.inspect_app(stateful_resource())["enabled"])
        self.assertTrue(s.inspect_app(stateful_resource(True))["enabled"])

    def test_enable_creates_reference_not_plaintext(self):
        before = s.inspect_app(stateful_resource())
        payload = s.changed_payload(before, "ghp_fake_test_registry", enable=True, monitor_connection=MONITOR_CONNECTION)
        config = payload["properties"]["configuration"]
        ref = next(i for i in config["secrets"] if i["name"] == s.SECRET_NAME)
        self.assertEqual(ref, {"name": s.SECRET_NAME, "value": MONITOR_CONNECTION})
        self.assertNotIn("keyVaultUrl", ref)
        env = payload["properties"]["template"]["containers"][0]["env"]
        self.assertIn({"name": s.ENV_NAME, "secretRef": s.SECRET_NAME}, env)
        self.assertFalse(any(e.get("value") == MONITOR_CONNECTION for e in env))
        self.assertEqual(payload["properties"]["template"]["scale"]["minReplicas"], 0)
        self.assertEqual(payload["properties"]["template"]["containers"][0]["image"], s.IMAGE)
        self.assertEqual(payload["identity"], {"type": "SystemAssigned"})

    def test_disable_preserves_base_config(self):
        payload = s.changed_payload(s.inspect_app(stateful_resource(True)), "ghp_fake_test_registry", enable=False)
        env = {x["name"]: x for x in payload["properties"]["template"]["containers"][0]["env"]}
        self.assertNotIn(s.ENV_NAME, env)
        self.assertEqual(env[s.TELEMETRY_FLAG]["value"], "false")
        self.assertEqual(len(payload["properties"]["configuration"]["secrets"]),1)

    def test_inspect_refuses_configuration_drift(self):
        for mutate in [
            lambda r: r["properties"]["template"]["scale"].update(minReplicas=1),
            lambda r: r["identity"].update(principalId="different"),
            lambda r: r["properties"]["configuration"]["ingress"].update(ipSecurityRestrictions=[{"name":"test"}]),
        ]:
            resource = stateful_resource()
            mutate(resource)
            with self.assertRaises(s.DeploymentError):
                s.inspect_app(resource)

    def test_insights_connection_rejects_wrong_resource_or_endpoint(self):
        raw = "InstrumentationKey=11111111-1111-1111-1111-111111111111;IngestionEndpoint=https://spaincentral-0.in.applicationinsights.azure.com/"
        resource = {"id":s.INSIGHTS_ID, "properties":{"ConnectionString":raw}}
        self.assertEqual(s.connection_string(resource),raw)
        invalid = deepcopy(resource)
        invalid["properties"]["ConnectionString"] = raw.replace("applicationinsights.azure.com","example.org")
        with self.assertRaises(s.DeploymentError):
            s.connection_string(invalid)

    def test_update_refuses_outside_window_before_any_api_calls(self):
        with patch.object(s,"now",return_value=datetime(2027,1,9,12,tzinfo=ZONE)):
            client = MagicMock()
            with self.assertRaises(s.DeploymentError):
                s.update(client, MagicMock(), True)
            self.assertEqual(client.mock_calls, [])

    def test_single_revision_implicit_traffic(self):
        for mode in ("missing", None, []):
            resource = stateful_resource()
            ingress = resource["properties"]["configuration"]["ingress"]
            if mode == "missing":
                ingress.pop("traffic", None)
            else:
                ingress["traffic"] = mode
            state = s.inspect_app(resource)
            self.assertEqual(state["traffic_mode"], "implicit")
            payload = s.changed_payload(state, "ghp_fake_test_registry", enable=True, monitor_connection=MONITOR_CONNECTION)
            self.assertNotIn("traffic", payload["properties"]["configuration"]["ingress"])

    def test_resolved_latest_revision_name_and_transport(self):
        resource = stateful_resource()
        ingress = resource["properties"]["configuration"]["ingress"]
        ingress["transport"] = "Http"
        ingress["traffic"] = [{"revisionName": "argulex--test", "weight": 100,
                               "latestRevision": False}]
        state = s.inspect_app(resource)
        self.assertEqual(state["traffic_mode"], "explicit")
        payload = s.changed_payload(state, "ghp_fake_test_registry", enable=True, monitor_connection=MONITOR_CONNECTION)
        result = payload["properties"]["configuration"]["ingress"]
        self.assertEqual(result["transport"], "http")
        self.assertEqual(result["traffic"], [{"latestRevision": True, "weight": 100}])

    def test_resolved_latest_ready_revision(self):
        resource = stateful_resource()
        p = resource["properties"]
        p["latestReadyRevisionName"] = "argulex--previous-ready"
        p["configuration"]["ingress"]["traffic"] = [
            {"revisionName":"argulex--previous-ready", "weight":100}]
        self.assertEqual(s.inspect_app(resource)["traffic_mode"], "explicit")

    def test_reject_traffic_drift(self):
        for traffic in [
            [{"revisionName":"unrelated", "weight":100}],
            [{"latestRevision":True, "weight":50}],
            [{"latestRevision":True, "weight":50}, {"revisionName":"argulex--test", "weight":50}],
            [{"latestRevision":True, "weight":100, "label":"canary"}],
        ]:
            resource = stateful_resource()
            resource["properties"]["configuration"]["ingress"]["traffic"] = traffic
            with self.assertRaises(s.DeploymentError):
                s.inspect_app(resource)
        resource = stateful_resource()
        resource["properties"]["configuration"]["ingress"]["transport"] = "tcp"
        with self.assertRaises(s.DeploymentError):
            s.inspect_app(resource)

    def test_refuses_no_monitor_connection(self):
        with self.assertRaises(s.DeploymentError):
            s.changed_payload(s.inspect_app(stateful_resource()), "ghp_fake_test_registry", enable=True)

    def test_existing_native_key_vault_reference_is_still_auditable(self):
        resource = stateful_resource(True)
        secret = resource["properties"]["configuration"]["secrets"][-1]
        secret.update(keyVaultUrl=s.VAULT_SECRET_URI, identity="system")
        state = s.inspect_app(resource)
        self.assertTrue(state["enabled"])
        self.assertEqual(state["secret_mode"], "key-vault-reference")

    def test_partial_prior_attempt_secret_can_be_inspected(self):
        resource = stateful_resource()
        resource["properties"]["configuration"]["secrets"].append({"name": s.SECRET_NAME})
        state = s.inspect_app(resource)
        self.assertFalse(state["enabled"])
        self.assertEqual(state["secret_mode"], "container-app-secret")
        resource["properties"]["configuration"]["secrets"].append({"name": "unexpected-secret"})
        with self.assertRaises(s.DeploymentError):
            s.inspect_app(resource)
