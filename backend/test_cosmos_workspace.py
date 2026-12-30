from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.cosmos_workspace import router, endpoint, Snapshot, save, remove, retrieve, list_saved, RETENTION_SECONDS
from backend.entra_auth import EntraGate, PilotAuth, AuthConfig, SESSION_COOKIE, ORIGIN
from backend.test_entra_auth import TENANT, CLIENT, USER

OWNER = TENANT + ":" + USER
PAYLOAD = {"question": "Public question", "answer": "Draft snapshot", "sources": [], "consent": True}

class WorkspaceTests(TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router)
        app.add_middleware(EntraGate)
        app.state.entra_auth = PilotAuth(AuthConfig(TENANT, CLIENT, USER, "synthetic"))
        self.app = app
        self.client = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 12345))
        self.key = app.state.entra_auth.sessions.put(True, 600)
        self.headers = {"Origin": ORIGIN}

    def signin(self):
        self.client.cookies.set(SESSION_COOKIE, self.key)

    def test_routes_require_auth_even_when_disabled(self):
        self.assertEqual(self.client.get("/workspaces").status_code, 401)
        self.app.state.entra_auth = None
        self.assertEqual(self.client.get("/workspaces").status_code, 401)

    def test_origin_consent_and_owner(self):
        self.signin()
        with patch("backend.cosmos_workspace.save") as mock:
            self.assertEqual(self.client.post("/workspaces", json=PAYLOAD).status_code, 403)
            self.assertEqual(self.client.post("/workspaces", json={**PAYLOAD,"owner":"other"},headers=self.headers).status_code,422)
            mock.assert_not_called()
            mock.return_value = {"id": "synthetic"}
            self.assertEqual(self.client.post("/workspaces",json=PAYLOAD,headers=self.headers).status_code,201)
            self.assertEqual(mock.call_args.args[0], OWNER)

    def test_request_size_cap(self):
        self.signin()
        self.assertEqual(self.client.post("/workspaces",content=b"x"*262145,
             headers={**self.headers, "Content-Type":"application/json"}).status_code,413)

    def test_snapshot_operations_scoped_to_owner(self):
        records = MagicMock()
        @contextmanager
        def fake():
            yield records
        with patch("backend.cosmos_workspace.container",fake):
            with self.assertRaises(Exception):
                save(OWNER, Snapshot(**{**PAYLOAD,"consent":False}))
            records.create_item.assert_not_called()
            item = save(OWNER,Snapshot(**PAYLOAD))
            body = records.create_item.call_args.kwargs["body"]
            self.assertEqual(body["owner"],OWNER)
            self.assertEqual(body["ttl"],RETENTION_SECONDS)
            self.assertNotIn("owner",item)
            records.read_item.return_value = body
            self.assertEqual(retrieve(OWNER,item["id"]),item)
            records.read_item.assert_called_with(item=item["id"],partition_key=OWNER)
            list_saved(OWNER)
            self.assertEqual(records.query_items.call_args.kwargs["partition_key"],OWNER)
            remove(OWNER,item["id"])
            records.delete_item.assert_called_with(item=item["id"],partition_key=OWNER)

    def test_disabled_and_invalid_endpoint(self):
        with patch.dict("os.environ",{"ARGULEX_COSMOS_ENABLED":"false"}):
            self.assertIsNone(endpoint())
        with patch.dict("os.environ",{"ARGULEX_COSMOS_ENABLED":"true","AZURE_COSMOS_ENDPOINT":"https://evil.invalid"}):
            with self.assertRaises(Exception):
                endpoint()

    def test_read_delete_routes_derive_owner(self):
        self.signin()
        item_id=uuid4()
        with patch("backend.cosmos_workspace.retrieve",return_value={}) as read, patch("backend.cosmos_workspace.remove") as delete:
            self.assertEqual(self.client.get("/workspaces/"+str(item_id)).status_code,200)
            read.assert_called_once_with(OWNER,item_id)
            self.assertEqual(self.client.delete("/workspaces/"+str(item_id),headers=self.headers).status_code,204)
            delete.assert_called_once_with(OWNER,item_id)

class ProvisionTests(TestCase):
    def test_free_tier_protection(self):
        from backend.configure_cosmos import validate_account
        from copy import deepcopy
        account = {"kind":"GlobalDocumentDB","properties":{
            "enableFreeTier":True,"disableLocalAuth":True,"capacity":{"totalThroughputLimit":1000},
            "locations":[{"locationName":"Spain Central","isZoneRedundant":False}],
            "documentEndpoint":"https://argulex-workspaces.documents.azure.com:443/",
            "provisioningState":"Succeeded","capabilities":[]}}
        validate_account(account)
        for key, value in (("enableFreeTier",False),("disableLocalAuth",False),
                           ("capacity",{"totalThroughputLimit":-1}),
                           ("capabilities",[{"name":"EnableServerless"}]),
                           ("locations",[{"locationName":"East US"}])):
            bad=deepcopy(account)
            bad["properties"][key]=value
            with self.assertRaises(ValueError):
                validate_account(bad)

    def test_container_protection(self):
        from backend.configure_cosmos import validate_container
        container={"resource":{"partitionKey":{"paths":["/owner"]},"defaultTtl":RETENTION_SECONDS}}
        validate_container(container,{"resource":{"throughput":400}})
        with self.assertRaises(ValueError):
            validate_container(container,{"resource":{"throughput":1000}})
