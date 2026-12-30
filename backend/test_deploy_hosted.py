from unittest import TestCase
from backend.deploy_hosted import (hosted_env,validate_bootstrap,deployment_payload,
                                   APP_ID,ENV_ID,PRINCIPAL,IMAGE,BOOTSTRAP,ORIGIN,VAULT_ENV,
                                   validate_environment,API_VERSION,DEPLOY_METHOD)


class HostedDeploymentTests(TestCase):
    def config(self):
        return {
            "ENTRA_TENANT_ID":"11111111-1111-4111-8111-111111111111",
            "ENTRA_CLIENT_ID":"22222222-2222-4222-8222-222222222222",
            "ENTRA_ALLOWED_USER_OBJECT_ID":"33333333-3333-4333-8333-333333333333",
            "AZURE_OPENAI_ENDPOINT":"https://sample.openai.azure.com",
            "AZURE_SEARCH_ENDPOINT":"https://sample.search.windows.net",
            "ARGULEX_AZURE_DEPLOYMENT":"gpt-4.1-mini",
            "ARGULEX_AZURE_EMBEDDING_DEPLOYMENT":"text-embedding-3-small",
            "AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT":"https://sample.cognitiveservices.azure.com",
            "AZURE_LANGUAGE_ENDPOINT":"https://sample.cognitiveservices.azure.com",
            "AZURE_OPENAI_API_KEY":"synthetic-key",
            "ENTRA_CLIENT_SECRET":"synthetic-secret",
            "AZURE_SEARCH_ADMIN_KEY":"synthetic-admin",
        }

    def resource(self):
        return {"id":APP_ID,"identity":{"type":"SystemAssigned","principalId":PRINCIPAL},
                "properties":{"environmentId":ENV_ID,"provisioningState":"Succeeded",
                              "workloadProfileName":"Consumption","configuration":{"ingress":None},
                              "template":{"containers":[{"name":"argulex","image":BOOTSTRAP}]}}}

    def test_env_only_nonsecret_settings(self):
        values = hosted_env(self.config())
        self.assertTrue(all(k not in values for k in VAULT_ENV))
        self.assertEqual(values["ENTRA_REDIRECT_URI"],ORIGIN+"/auth/callback")
        self.assertEqual(values["ARGULEX_KEY_VAULT_AUTH"],"managed")
        self.assertEqual(values["ARGULEX_VECTOR_SEARCH"],"azure")
        self.assertNotIn("AZURE_SEARCH_ADMIN_KEY",values)

    def test_payload_private_digest_pinned(self):
        name = validate_bootstrap(self.resource())
        payload = deployment_payload(name,hosted_env(self.config()),"synthetic-pull-token", {"project":"argulex"})
        properties = payload["properties"]
        self.assertNotIn("ingress",properties["configuration"])
        self.assertEqual(API_VERSION,"2025-02-02-preview")
        self.assertEqual(DEPLOY_METHOD,"PUT")
        self.assertEqual(payload["tags"],{"project":"argulex"})
        self.assertEqual(properties["environmentId"],ENV_ID)
        self.assertEqual(properties["workloadProfileName"],"Consumption")
        self.assertEqual(payload["identity"],{"type":"SystemAssigned"})
        self.assertEqual(properties["template"]["containers"][0]["image"],IMAGE)
        self.assertNotIn("synthetic-pull-token",str(properties["template"]))
        self.assertEqual(properties["configuration"]["secrets"][0]["value"],"synthetic-pull-token")
        self.assertEqual(properties["template"]["scale"],{"minReplicas":1,"maxReplicas":1})

    def test_reject_public_or_changed_app(self):
        resource = self.resource()
        resource["properties"]["configuration"]["ingress"]={"external":True}
        with self.assertRaises(ValueError):
            validate_bootstrap(resource)
        resource = self.resource()
        resource["properties"]["configuration"]["secrets"]=[{"name":"existing"}]
        with self.assertRaises(ValueError):
            validate_bootstrap(resource)


    def test_validate_standard_environment_not_express(self):
        env = {"id":ENV_ID,"location":"Spain Central",
               "properties":{"provisioningState":"Succeeded",
                   "defaultDomain":ORIGIN.removeprefix("https://").split(".",1)[1],
                   "workloadProfiles":[{"name":"Consumption","workloadProfileType":"Consumption"}]}}
        validate_environment(env)
        env["properties"]["workloadProfiles"] = None
        with self.assertRaisesRegex(ValueError,"Unexpected environment"):
            validate_environment(env)
