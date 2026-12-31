"""Hosted pilot tests: no real credentials or network calls."""
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from contextlib import ExitStack

from fastapi.testclient import TestClient
from backend.entra_auth import AuthConfigurationError, PilotAuth, start_auth
from backend.main import app
from backend.test_entra_auth import ENV, fake_idp
from backend.prepare_container import stage_context, RUNTIME, RELEASE

ORIGIN = "https://argulex.example.spaincentral.azurecontainerapps.io"
HOSTED = {**ENV, "ARGULEX_HOSTED_MODE": "true", "ARGULEX_HOSTED_ORIGIN": ORIGIN,
          "ENTRA_REDIRECT_URI": ORIGIN + "/auth/callback", "ARGULEX_VECTOR_SEARCH": "azure",
          "ARGULEX_CORPUS_RELEASE": "test-only"}
HEADERS = {"Origin": ORIGIN}


class HostedTests(TestCase):
    def test_auth_configuration(self):
        for invalid in (
            {"ARGULEX_AUTH_ENABLED": "false"},
            {"ARGULEX_HOSTED_ORIGIN": "http://argulex.example.azurecontainerapps.io"},
            {"ARGULEX_HOSTED_ORIGIN": "https://evil.invalid"},
            {"ARGULEX_HOSTED_ORIGIN": ORIGIN + "/some-path"},
            {"ENTRA_REDIRECT_URI": "http://localhost:8002/auth/callback"},
        ):
            with patch.dict(os.environ, {**HOSTED, **invalid}), self.assertRaises(AuthConfigurationError):
                start_auth()

    def test_no_local_vector_fallback_at_startup(self):
        with patch.dict(os.environ, {**HOSTED, "ARGULEX_VECTOR_SEARCH": "local"}):
            with self.assertRaisesRegex(RuntimeError, "verified Azure vector release"), TestClient(app):
                pass

    def test_https_login_routes_and_secure_cookie(self):
        identity = fake_idp()
        with ExitStack() as stack:
            for cm in (patch.dict(os.environ, HOSTED),
                       patch.object(PilotAuth, "client", return_value=identity),
                       patch("backend.main.corpus_config", return_value=([], Path("."), {"case_count": 1})),
                       patch("backend.main.get_index"),
                       patch("backend.main.get_case_metadata", return_value={"1": {}})):
                stack.enter_context(cm)
            client = stack.enter_context(TestClient(app, base_url=ORIGIN,
                                  client=("203.0.113.1", 5000), follow_redirects=False))
            self.assertEqual(client.get("/app").status_code, 303)
            self.assertEqual(client.get("/corpus").status_code, 401)
            self.assertEqual(client.get("/auth/status", headers={"Host": "evil.invalid"}).status_code, 403)
            login = client.get("/auth/login")
            self.assertIn("Secure", login.headers["set-cookie"])
            self.assertEqual(identity.initiate_auth_code_flow.call_args.kwargs["redirect_uri"], ORIGIN + "/auth/callback")
            result = client.get("/auth/callback?code=synthetic&state=synthetic-state")
            self.assertEqual(result.status_code, 303)
            self.assertTrue(all("Secure" in value for value in result.headers.get_list("set-cookie")))
            self.assertEqual(client.get("/app").status_code, 200)
            self.assertEqual(client.get("/streamresponse?prompt=example").status_code, 405)
            self.assertEqual(client.post("/update", headers=HEADERS, json=[]).status_code, 403)
            self.assertEqual(client.get("/documents/archive/id").status_code, 403)
            self.assertEqual(client.post("/auth/logout", headers={"Origin": "https://evil.invalid"}).status_code, 403)
            self.assertEqual(client.post("/auth/logout", headers=HEADERS).status_code, 303)
            self.assertFalse(client.get("/auth/status").json()["signed_in"])


class OptionalLocalKeywordTests(TestCase):
    def setUp(self):
        from backend.hybrid_search import keyword_search
        keyword_search.cache_clear()
        self.addCleanup(keyword_search.cache_clear)

    def test_cloud_image_without_local_chroma_adapter(self):
        from backend.hybrid_search import keyword_search
        real_import = __import__
        for missing in ("llama_index.vector_stores", "llama_index.vector_stores.chroma"):
            def import_without_adapter(name, *args, **kwargs):
                if name == "llama_index.vector_stores.chroma":
                    raise ModuleNotFoundError("Optional adapter absent", name=missing)
                return real_import(name, *args, **kwargs)
            with patch("builtins.__import__", side_effect=import_without_adapter):
                self.assertIsNone(keyword_search(Mock()))

    def test_broken_installed_adapter_is_not_silently_ignored(self):
        from backend.hybrid_search import keyword_search
        real_import = __import__
        def import_broken_adapter(name, *args, **kwargs):
            if name == "llama_index.vector_stores.chroma":
                raise ModuleNotFoundError("Missing transitive dependency", name="unexpected_dependency")
            return real_import(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=import_broken_adapter):
            with self.assertRaises(ModuleNotFoundError):
                keyword_search(Mock())


class PackagingTests(TestCase):
    def test_allowlisted_context(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def write(name, value="synthetic"):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(value)
            for name in RUNTIME:
                write("backend/" + name)
            for name in ("Dockerfile", "requirements-cloud.txt", ".dockerignore"):
                write("deploy/" + name)
            prefix = "backend/corpora/" + RELEASE
            digest = "a" * 64
            write(prefix + "/index/manifest.json", json.dumps({
                "embedding_model": "azure-openai/text-embedding-3-small", "embedding_dimensions": 512,
                "passage_digest": digest, "case_count": 1, "passage_count": 2, "keyword_release": "v3",
            }))
            write(prefix + "/index/azure-vector-ready.json", json.dumps({
                "passage_digest": digest, "dimensions": 512, "passage_count": 2,
                "keyword_index": "argulex-v3", "vector_index": "argulex-" + RELEASE + "-vec-aaaaaaaa",
                "search_host": "argulex-index.search.windows.net",
            }))
            write(prefix + "/opinions/1/data.json", "{}")
            write(prefix + "/opinions/1/opinion.txt")
            write(prefix + "/index/chroma/chroma.sqlite3")
            write("backend/.env", "FAKE_SECRET=not-for-image")
            output = root / "out"
            self.assertEqual(stage_context(output, root=root), (1, 2))
            self.assertFalse((output / "backend/.env").exists())
            self.assertFalse((output / prefix / "index/chroma").exists())
            self.assertTrue((output / prefix / "opinions/1/opinion.txt").is_file())
            with self.assertRaises(ValueError):
                stage_context(output, root=root)
