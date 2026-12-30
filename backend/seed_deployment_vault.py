"""Transfer explicitly allowlisted local runtime credentials to ArguLex Key Vault.

Dry run by default. No secret values are printed, stored in arguments, or copied
into the Docker image. Existing differing secrets require deliberate rotation.
"""
import argparse
import hmac
from contextlib import closing
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from backend.key_vault import SECRET_NAMES

VAULT_URL = "https://argulex-vault.vault.azure.net/"
REQUIRED = ("ENTRA_CLIENT_SECRET", "AZURE_OPENAI_API_KEY", "AZURE_SEARCH_QUERY_KEY")
OPTIONAL = ("AZURE_DOCUMENT_INTELLIGENCE_KEY", "AZURE_APPCONFIG_CONNECTION_STRING",
            "GROQ_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY")


def selected_secrets(config):
    if (config.get("AZURE_KEY_VAULT_URL") or "").rstrip("/") != VAULT_URL.rstrip("/"):
        raise ValueError("Local configuration must point to the existing ArguLex vault.")
    missing = [name for name in REQUIRED if not (config.get(name) or "").strip()]
    if missing:
        raise ValueError("Required local credential names missing: " + ", ".join(missing))
    # A UUID is an Entra Secret ID, not its generated Value.
    try:
        UUID(config["ENTRA_CLIENT_SECRET"].strip())
    except ValueError:
        pass
    else:
        raise ValueError("ENTRA_CLIENT_SECRET looks like a Secret ID; use the Value.")
    return {SECRET_NAMES[name]: config[name].strip() for name in (*REQUIRED, *OPTIONAL)
            if (config.get(name) or "").strip()}


class VaultConflict(ValueError):
    pass


def publish(client, values):
    existing = {item.name for item in client.list_properties_of_secrets()}
    # Verify all existing names first: do not silently rotate or replace.
    for name, value in values.items():
        if name in existing:
            current = client.get_secret(name).value
            if not isinstance(current, str) or not hmac.compare_digest(current.encode(), value.encode()):
                raise VaultConflict(f"Existing vault secret {name} differs; review and rotate it explicitly.")
    created = []
    for name, value in values.items():
        if name not in existing:
            client.set_secret(name, value)
            created.append(name)
            print(f"Created {name}.")
        else:
            print(f"Verified existing {name}.")
    return created


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create missing secrets in the existing ArguLex vault.")
    args = parser.parse_args()
    try:
        config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
        values = selected_secrets(config)
    except ValueError as error:
        parser.error(str(error))
    print("Destination: " + VAULT_URL)
    print("Selected secret names (not values):")
    for name in values:
        print("  " + name)
    print("Existing azure-language-key is not modified.")
    if not args.apply:
        print("Dry run only. Repeat with --apply to create missing secrets.")
        return
    from azure.identity import AzureCliCredential
    from azure.keyvault.secrets import SecretClient
    try:
        with closing(AzureCliCredential(process_timeout=15)) as credential, SecretClient(
            vault_url=VAULT_URL, credential=credential, logging_enable=False,
            retry_total=0, connection_timeout=5, read_timeout=15,
        ) as client:
            created = publish(client, values)
    except VaultConflict as error:
        parser.error(str(error))
    except Exception:
        parser.error("Vault operation failed. Check the Azure CLI identity, networking and required secret permissions. Rerun safely after resolving.")
    print(f"Vault seed complete: {len(created)} created, {len(values)-len(created)} already matched.")


if __name__ == "__main__":
    main()
