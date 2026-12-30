from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
import os
import sys

from backend.key_vault import KeyVaultConfigurationError, load_vault_secrets, _fetch_secrets
from backend.main import app
from fastapi.testclient import TestClient

URL = "https://argulex-test.vault.azure.net"
SETTINGS = {"AZURE_KEY_VAULT_URL": URL, "ARGULEX_KEY_VAULT_SECRETS": "AZURE_LANGUAGE_KEY", "ARGULEX_KEY_VAULT_AUTH": "cli"}


class KeyVaultTests(TestCase):
    def test_disabled_never_contacts_vault(self):
        with patch.dict(os.environ, {"AZURE_KEY_VAULT_URL":"","ARGULEX_KEY_VAULT_SECRETS":""}), patch("backend.key_vault._fetch_secrets") as fetch:
            self.assertEqual(load_vault_secrets(), 0)
            fetch.assert_not_called()

    def test_selected_vault_value_replaces_stale_environment(self):
        with patch.dict(os.environ, {**SETTINGS, "AZURE_LANGUAGE_KEY":"stale", "GROQ_API_KEY":"unchanged"}), patch("backend.key_vault._fetch_secrets", return_value={"AZURE_LANGUAGE_KEY":"test-value"}) as fetch:
            self.assertEqual(load_vault_secrets(), 1)
            self.assertEqual(os.environ["AZURE_LANGUAGE_KEY"], "test-value")
            self.assertEqual(os.environ["GROQ_API_KEY"], "unchanged")
            fetch.assert_called_once_with(URL,["AZURE_LANGUAGE_KEY"],"cli")

    def test_untrusted_urls_and_admin_key_not_allowed(self):
        for overrides in (
            {"AZURE_KEY_VAULT_URL": "https://example.invalid"},
            {"AZURE_KEY_VAULT_URL": "https://argulex-test.vault.azure.net@elsewhere.invalid"},
            {"ARGULEX_KEY_VAULT_SECRETS":"AZURE_SEARCH_ADMIN_KEY"},
            {"ARGULEX_KEY_VAULT_SECRETS":"AZURE_LANGUAGE_KEY,AZURE_LANGUAGE_KEY"},
            {"ARGULEX_KEY_VAULT_SECRETS":""},
            {"ARGULEX_KEY_VAULT_AUTH":"unexpected"},
        ):
            with patch.dict(os.environ,{**SETTINGS,**overrides}), patch("backend.key_vault._fetch_secrets") as fetch:
                with self.assertRaises(KeyVaultConfigurationError):
                    load_vault_secrets()
                fetch.assert_not_called()

    def test_sdk_requests_only_explicit_secret_names_and_closes(self):
        identity = ModuleType("azure.identity")
        identity.AzureCliCredential = MagicMock()
        identity.ManagedIdentityCredential = MagicMock()
        keyvault = ModuleType("azure.keyvault.secrets")
        keyvault.SecretClient = MagicMock()
        client = keyvault.SecretClient.return_value.__enter__.return_value
        client.get_secret.side_effect = [SimpleNamespace(value="lang"), SimpleNamespace(value="groq")]
        with patch.dict(sys.modules,{"azure.identity":identity,"azure.keyvault.secrets":keyvault}):
            values = _fetch_secrets(URL, ["AZURE_LANGUAGE_KEY","GROQ_API_KEY"], "cli")
        self.assertEqual(values, {"AZURE_LANGUAGE_KEY":"lang","GROQ_API_KEY":"groq"})
        self.assertEqual([c.args[0] for c in client.get_secret.call_args_list],["azure-language-key","groq-api-key"])
        identity.AzureCliCredential.assert_called_once_with(process_timeout=10)
        identity.AzureCliCredential.return_value.close.assert_called_once()
        identity.ManagedIdentityCredential.assert_not_called()
        self.assertEqual(keyvault.SecretClient.call_args.kwargs["retry_total"],0)

    def test_failure_does_not_partially_change_environment(self):
        with patch.dict(os.environ,{**SETTINGS,"AZURE_LANGUAGE_KEY":"old"}), patch("backend.key_vault._fetch_secrets", side_effect=KeyVaultConfigurationError("Could not load")):
            with self.assertRaises(KeyVaultConfigurationError):
                load_vault_secrets()
            self.assertEqual(os.environ["AZURE_LANGUAGE_KEY"],"old")

    def test_sdk_failure_is_sanitized(self):
        identity = ModuleType("azure.identity")
        identity.AzureCliCredential = MagicMock()
        identity.ManagedIdentityCredential = MagicMock()
        keyvault = ModuleType("azure.keyvault.secrets")
        keyvault.SecretClient = MagicMock()
        keyvault.SecretClient.return_value.__enter__.return_value.get_secret.side_effect=RuntimeError("do not expose runtime detail")
        with patch.dict(sys.modules,{"azure.identity":identity,"azure.keyvault.secrets":keyvault}):
            with self.assertRaises(KeyVaultConfigurationError) as error:
                _fetch_secrets(URL,["AZURE_LANGUAGE_KEY"],"cli")
        self.assertNotIn("do not expose",str(error.exception))

    def test_startup_fetches_once_not_per_request(self):
        with patch.dict(os.environ,SETTINGS), patch("backend.key_vault._fetch_secrets",return_value={"AZURE_LANGUAGE_KEY":"test-value"}) as fetch:
            with TestClient(app) as client:
                self.assertEqual(client.get("/").status_code,200)
                self.assertEqual(client.get("/documents").status_code,200)
            fetch.assert_called_once()
