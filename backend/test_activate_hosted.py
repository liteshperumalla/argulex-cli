from unittest import TestCase

from backend.activate_hosted import (
    verify_app, verify_revision, registry_token, activation_payload,
    DeploymentError, APP_ID, ENV_ID, PRINCIPAL, IMAGE, REGISTRY_SECRET,
)


class ActivateTests(TestCase):
    def resource(self):
        return {
            "id":APP_ID, "identity":{"type":"SystemAssigned","principalId":PRINCIPAL},
            "properties":{
                "environmentId":ENV_ID,"provisioningState":"Succeeded",
                "workloadProfileName":"Consumption","latestRevisionName":"argulex--latest",
                "configuration":{"activeRevisionsMode":"Single","ingress":None,
                    "secrets":[{"name":REGISTRY_SECRET}],
                    "registries":[{"server":"ghcr.io","username":"liteshperumalla",
                                   "passwordSecretRef":REGISTRY_SECRET}]},
                "template":{"containers":[{"name":"argulex","image":IMAGE,
                                            "env":[{"name":"ARGULEX_AUTH_ENABLED","value":"true"}]}]},
            },
        }

    def test_healthy_private_release_required(self):
        resource=self.resource()
        self.assertEqual(verify_app(resource,{"ARGULEX_AUTH_ENABLED":"true"}),("argulex","argulex--latest"))
        verify_revision({"properties":{"healthState":"Healthy","runningState":"Running","replicas":1}})
        with self.assertRaises(DeploymentError):
            verify_revision({"properties":{"healthState":"Unhealthy","runningState":"Running","replicas":1}})
        with self.assertRaises(DeploymentError):
            verify_app(resource,{"ARGULEX_AUTH_ENABLED":"false"})
        resource["properties"]["configuration"]["ingress"]={"external":True}
        with self.assertRaises(DeploymentError):
            verify_app(resource,{"ARGULEX_AUTH_ENABLED":"true"})

    def test_public_https_scale_zero_and_rollback(self):
        for close in (False,True):
            payload=activation_payload("argulex",{"ARGULEX_AUTH_ENABLED":"true"},
                                       "synthetic-token",{"project":"argulex"},close=close)
            p=payload["properties"]
            self.assertEqual(payload["identity"],{"type":"SystemAssigned"})
            self.assertEqual(p["template"]["scale"]["minReplicas"],0)
            self.assertEqual(p["template"]["scale"]["maxReplicas"],1)
            self.assertNotIn("synthetic-token",str(p["template"]))
            if close:
                self.assertNotIn("ingress",p["configuration"])
            else:
                ingress=p["configuration"]["ingress"]
                self.assertFalse(ingress["allowInsecure"])
                self.assertTrue(ingress["external"])
                self.assertEqual(ingress["targetPort"],8000)
                self.assertEqual(p["template"]["scale"]["rules"][0]["http"]["metadata"]["concurrentRequests"],"10")

    def test_registry_secret_reuse_only_expected(self):
        self.assertEqual(registry_token({"value":[{"name":REGISTRY_SECRET,"value":"ghp_synthetic"}]}),"ghp_synthetic")
        with self.assertRaises(DeploymentError):
            registry_token({"value":[{"name":"other","value":"synthetic"}]})
