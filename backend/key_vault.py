"""Optional, bounded Key Vault bootstrap using an explicit Entra identity."""
import logging
import os
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

logger = logging.getLogger(__name__)

# Never retrieve search administrator keys or arbitrary secrets into the API.
SECRET_NAMES = {
    "GROQ_API_KEY": "groq-api-key",
    "OPENROUTER_API_KEY": "openrouter-api-key",
    "GEMINI_API_KEY": "gemini-api-key",
    "AZURE_OPENAI_API_KEY": "azure-openai-api-key",
    "AZURE_SEARCH_QUERY_KEY": "azure-search-query-key",
    "AZURE_APPCONFIG_CONNECTION_STRING": "azure-appconfig-connection-string",
    "AZURE_DOCUMENT_INTELLIGENCE_KEY": "azure-document-intelligence-key",
    "AZURE_LANGUAGE_KEY": "azure-language-key",
    "ENTRA_CLIENT_SECRET": "entra-client-secret",
}


class KeyVaultConfigurationError(RuntimeError):
    """A sanitized error that never includes a secret or provider response."""


def _setting(name, config):
    return os.environ.get(name, config.get(name) or "").strip()


def _fetch_secrets(url, selected, auth):
    try:
        from azure.identity import AzureCliCredential, ManagedIdentityCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError:
        raise KeyVaultConfigurationError(
            "Install azure-identity and azure-keyvault-secrets to enable Key Vault."
        ) from None

    try:
        credential = (
            AzureCliCredential(process_timeout=10)
            if auth == "cli" else ManagedIdentityCredential()
        )
        with closing(credential), SecretClient(
            vault_url=url, credential=credential, retry_total=0,
            connection_timeout=5, read_timeout=10,
            logging_enable=False,
        ) as client:
            values = {}
            for name in selected:
                value = client.get_secret(SECRET_NAMES[name]).value
                if not isinstance(value, str) or not value.strip():
                    raise KeyVaultConfigurationError("A configured Key Vault secret is empty.")
                values[name] = value
            return values
    except KeyVaultConfigurationError:
        raise
    except Exception:
        # Authentication and SDK error strings may contain sensitive details.
        raise KeyVaultConfigurationError(
            "Key Vault could not load the configured secrets. Check Entra sign-in, vault URL, RBAC, networking and secret names."
        ) from None


def load_vault_secrets():
    """Opt-in, all-or-nothing load into process memory on backend startup."""
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    url = _setting("AZURE_KEY_VAULT_URL", config).rstrip("/")
    raw_names = _setting("ARGULEX_KEY_VAULT_SECRETS", config)
    if not url and not raw_names:
        return 0
    auth = _setting("ARGULEX_KEY_VAULT_AUTH", config) or "cli"
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise KeyVaultConfigurationError("Use a valid HTTPS Azure Key Vault URI.") from None
    if (
        parsed.scheme != "https" or not parsed.hostname
        or not parsed.hostname.endswith(".vault.azure.net")
        or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment
        or auth not in ("cli", "managed")
    ):
        raise KeyVaultConfigurationError("Use the HTTPS Azure Key Vault URI and cli or managed authentication.")
    selected = [name.strip() for name in raw_names.split(",") if name.strip()]
    if not selected or len(set(selected)) != len(selected) or any(name not in SECRET_NAMES for name in selected):
        raise KeyVaultConfigurationError("Select unique supported environment variable names in ARGULEX_KEY_VAULT_SECRETS.")

    # Do not fall back to potentially stale .env keys when vault mode is enabled.
    # Do not change the process environment until every requested read succeeds.
    values = _fetch_secrets(url, selected, auth)
    os.environ.update(values)
    logger.info("Loaded %d configured credential(s) from Azure Key Vault.", len(values))
    return len(values)


if __name__ == "__main__":
    try:
        count = load_vault_secrets()
    except KeyVaultConfigurationError as error:
        raise SystemExit(str(error)) from None
    print(f"Key Vault verification: {count} configured credential(s) loaded; values not displayed.")
    if not count:
        raise SystemExit("Configure the Key Vault URI and selected secrets first.")
