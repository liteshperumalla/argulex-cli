from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from backend.seed_deployment_vault import VAULT_URL, selected_secrets, publish


class SeedVaultTests(TestCase):
    def config(self):
        return {"AZURE_KEY_VAULT_URL": VAULT_URL,
                "ENTRA_CLIENT_SECRET": "synthetic-secret",
                "AZURE_OPENAI_API_KEY": "synthetic-openai",
                "AZURE_SEARCH_QUERY_KEY": "synthetic-query",
                "AZURE_SEARCH_ADMIN_KEY": "synthetic-admin",
                "GROQ_API_KEY": "synthetic-groq",
                "AZURE_LANGUAGE_KEY": "synthetic-language"}

    def test_only_allowed_secret_names(self):
        values = selected_secrets(self.config())
        self.assertEqual(set(values), {"entra-client-secret", "azure-openai-api-key",
                                       "azure-search-query-key", "groq-api-key"})

    def test_wrong_vault_or_secret_id(self):
        for changes in ({"AZURE_KEY_VAULT_URL": "https://other.vault.azure.net"},
                        {"ENTRA_CLIENT_SECRET": "11111111-1111-4111-8111-111111111111"},
                        {"AZURE_OPENAI_API_KEY": ""}):
            with self.assertRaises(ValueError):
                selected_secrets({**self.config(), **changes})

    def test_idempotent_create(self):
        client = Mock()
        client.list_properties_of_secrets.return_value = [SimpleNamespace(name="one")]
        client.get_secret.return_value = SimpleNamespace(value="existing")
        self.assertEqual(publish(client, {"one":"existing", "two":"new"}), ["two"])
        client.set_secret.assert_called_once_with("two", "new")

    def test_no_overwrites_on_conflict(self):
        client = Mock()
        client.list_properties_of_secrets.return_value = [SimpleNamespace(name="one")]
        client.get_secret.return_value = SimpleNamespace(value="existing")
        with self.assertRaisesRegex(ValueError, "differs"):
            publish(client, {"two":"new", "one":"different"})
        client.set_secret.assert_not_called()
