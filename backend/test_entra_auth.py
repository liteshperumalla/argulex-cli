import os
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from backend.entra_auth import AuthConfigurationError, ExpiringStore, PilotAuth, start_auth, ORIGIN
from backend.main import app

TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
USER = "33333333-3333-4333-8333-333333333333"
ENV = {
    "ARGULEX_AUTH_ENABLED":"true",
    "ENTRA_TENANT_ID":TENANT, "ENTRA_CLIENT_ID":CLIENT,
    "ENTRA_ALLOWED_USER_OBJECT_ID":USER, "ENTRA_CLIENT_SECRET":"test-only",
    "ENTRA_REDIRECT_URI": ORIGIN+"/auth/callback",
    "AZURE_KEY_VAULT_URL":"", "ARGULEX_KEY_VAULT_SECRETS":"",
    "ARGULEX_TELEMETRY_ENABLED":"false",
}
ORIGIN_HEADER = {"Origin":ORIGIN}

def fake_idp(**overrides):
    identity=MagicMock()
    identity.initiate_auth_code_flow.return_value={
        "state":"synthetic-state",
        "auth_uri":"https://login.microsoftonline.com/test/oauth2/v2.0/authorize?state=synthetic-state",
    }
    claims={"tid":TENANT,"oid":USER,"aud":CLIENT,
            "iss":f"https://login.microsoftonline.com/{TENANT}/v2.0",
            "exp":time.time()+3600}
    claims.update(overrides)
    identity.acquire_token_by_auth_code_flow.return_value={
        "id_token_claims":claims, "access_token":"test-not-stored"
    }
    return identity


def local_client(**kwargs):
    return TestClient(app,base_url=ORIGIN,client=("127.0.0.1",50000),follow_redirects=False,**kwargs)


class EntraTests(TestCase):
    def test_disabled_default(self):
        with patch.dict(os.environ,{"ARGULEX_AUTH_ENABLED":"false","AZURE_KEY_VAULT_URL":"",
                                   "ARGULEX_KEY_VAULT_SECRETS":"","ARGULEX_TELEMETRY_ENABLED":"false"}):
            with TestClient(app) as client:
                self.assertEqual(client.get("/app").status_code,200)
                self.assertFalse(client.get("/auth/status").json()["enabled"])

    def test_missing_config_fails_closed(self):
        with patch.dict(os.environ,{**ENV,"ENTRA_CLIENT_SECRET":""}):
            with self.assertRaises(AuthConfigurationError):
                start_auth()

    def test_secret_id_rejected_at_startup(self):
        with patch.dict(os.environ,{**ENV,"ENTRA_CLIENT_SECRET":CLIENT}):
            with self.assertRaisesRegex(AuthConfigurationError, "Secret ID"):
                start_auth()

    def test_token_exchange_failure_distinguished_from_claim_rejection(self):
        identity = fake_idp()
        identity.acquire_token_by_auth_code_flow.return_value = {
            "error": "invalid_client", "error_codes": [7000215],
            "error_description": "untrusted-provider-detail: synthetic-sensitive-data",
        }
        with patch.dict(os.environ,ENV),patch.object(PilotAuth,"client",return_value=identity),local_client() as client:
            client.get("/auth/login")
            with self.assertLogs("backend.entra_auth", level="WARNING") as logs:
                response = client.get("/auth/callback?code=synthetic&state=synthetic-state")
            self.assertEqual(response.status_code,502)
            self.assertIn("AADSTS7000215",response.json()["detail"])
            self.assertNotIn("synthetic-sensitive-data",response.text)
            self.assertNotIn("synthetic-sensitive-data"," ".join(logs.output))
            self.assertFalse(client.get("/auth/status").json()["signed_in"])

    def test_missing_id_token_has_safe_diagnostic(self):
        identity = fake_idp()
        identity.acquire_token_by_auth_code_flow.return_value = {"access_token":"synthetic-sensitive-data"}
        with patch.dict(os.environ,ENV),patch.object(PilotAuth,"client",return_value=identity),local_client() as client:
            client.get("/auth/login")
            response = client.get("/auth/callback?code=synthetic&state=synthetic-state")
            self.assertEqual(response.status_code,502)
            self.assertNotIn("synthetic-sensitive-data",response.text)
            self.assertFalse(client.get("/auth/status").json()["signed_in"])

    def test_store_expiry_and_one_use(self):
        store=ExpiringStore(2)
        key=store.put({"state":"value"},10)
        self.assertEqual(store.get(key,consume=True),{"state":"value"})
        self.assertIsNone(store.get(key))
        expired=store.put(True,-1)
        self.assertIsNone(store.get(expired))

    def test_protected_pages_and_apis(self):
        with patch.dict(os.environ,ENV),local_client() as client:
            self.assertEqual(client.get("/app").headers["location"],"/auth/login")
            self.assertEqual(client.get("/documents").status_code,303)
            self.assertEqual(client.get("/corpus").status_code,401)
            self.assertEqual(client.post("/streamresponse",json={"prompt":"test"},headers=ORIGIN_HEADER).status_code,401)
            self.assertEqual(client.get("/documents/archive/33333333-3333-4333-8333-333333333333").status_code,401)
            self.assertEqual(client.get("/openapi.json").status_code,401)
            self.assertEqual(client.get("/auth/status").json(),{"enabled":True,"signed_in":False})

    def test_host_and_origin_restrictions(self):
        with patch.dict(os.environ,ENV),local_client() as client:
            self.assertEqual(client.get("/auth/login",headers={"Host":"evil.invalid"}).status_code,403)
            self.assertEqual(client.post("/streamresponse",json={"prompt":"test"},headers={"Origin":"https://evil.invalid"}).status_code,403)
            self.assertEqual(client.post("/streamresponse",json={"prompt":"test"}).status_code,403)
        with patch.dict(os.environ,ENV),TestClient(app,base_url=ORIGIN,client=("203.0.113.10",50000)) as client:
            self.assertEqual(client.get("/auth/status").status_code,403)

    def test_login_callback_protected_access_and_logout(self):
        identity=fake_idp()
        with patch.dict(os.environ,ENV),patch.object(PilotAuth,"client",return_value=identity),local_client() as client:
            login=client.get("/auth/login")
            self.assertEqual(login.status_code,303)
            self.assertIn("HttpOnly",login.headers["set-cookie"])
            self.assertIn("SameSite=lax",login.headers["set-cookie"])
            response=client.get("/auth/callback?code=synthetic&state=synthetic-state")
            self.assertEqual(response.status_code,303)
            self.assertEqual(response.headers["location"],"/app")
            self.assertNotIn("test-not-stored",response.headers["set-cookie"])
            self.assertEqual(client.get("/auth/status").json(),{"enabled":True,"signed_in":True})
            self.assertEqual(client.get("/app").status_code,200)
            self.assertEqual(client.get("/documents").headers["cache-control"],"no-store")
            self.assertEqual(client.get("/streamresponse?prompt=example").status_code,405)
            self.assertEqual(client.get("/auth/callback?code=synthetic&state=synthetic-state").status_code,400)
            self.assertEqual(client.post("/auth/logout",headers={"Origin":"https://evil.invalid"}).status_code,403)
            logout=client.post("/auth/logout",headers=ORIGIN_HEADER)
            self.assertEqual(logout.headers["location"],"/auth/signed-out")
            self.assertFalse(client.get("/auth/status").json()["signed_in"])
            self.assertEqual(client.get("/documents").status_code,303)
            identity.acquire_token_by_auth_code_flow.assert_called_once()

    def test_wrong_state_never_exchanges_code(self):
        identity=fake_idp()
        with patch.dict(os.environ,ENV),patch.object(PilotAuth,"client",return_value=identity),local_client() as client:
            client.get("/auth/login")
            self.assertEqual(client.get("/auth/callback?code=synthetic&state=wrong").status_code,400)
            self.assertEqual(client.get("/auth/callback?code=synthetic&state=synthetic-state").status_code,400)
            identity.acquire_token_by_auth_code_flow.assert_not_called()

    def test_claim_allowlist(self):
        for overrides in (
            {"oid":"44444444-4444-4444-8444-444444444444"},
            {"tid":"44444444-4444-4444-8444-444444444444"},
            {"aud":"44444444-4444-4444-8444-444444444444"},
            {"iss":"https://evil.invalid"},
            {"exp":time.time()-1},
        ):
            identity=fake_idp(**overrides)
            with patch.dict(os.environ,ENV),patch.object(PilotAuth,"client",return_value=identity),local_client() as client:
                client.get("/auth/login")
                self.assertEqual(client.get("/auth/callback?code=synthetic&state=synthetic-state").status_code,403)
                self.assertFalse(client.get("/auth/status").json()["signed_in"])
