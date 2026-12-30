"""Deploy the verified ArguLex image to its existing, private bootstrap app.

Dry run by default. The GitHub pull token is entered locally and sent only to
the Azure Resource Manager API as a Container Apps secret, never as a CLI
argument, in a file, in the container image, or in an environment variable.
The script does not enable ingress. One replica is used only for startup tests.
"""
import argparse
import getpass
import re
from contextlib import closing
from pathlib import Path
from uuid import UUID

import httpx
from dotenv import dotenv_values

SUBSCRIPTION = "5d81b42c-ca91-4c68-bba6-6c571439c51c"
RESOURCE_GROUP = "rg-Argulex"
APP_NAME = "argulex"
ENVIRONMENT = "argulex-env"
PRINCIPAL = "e74582a2-124e-4880-916e-c82d608e40e3"
ORIGIN = "https://argulex.bluesmoke-08cd21af.spaincentral.azurecontainerapps.io"
VAULT = "https://argulex-vault.vault.azure.net/"
IMAGE = "ghcr.io/liteshperumalla/argulex-cloud@sha256:1ec025478a2f72309b98479b002218c64ef3c8a1841443cefd13ea5272418a68"
BOOTSTRAP = "mcr.microsoft.com/k8se/quickstart:latest"
ARM = "https://management.azure.com"
RESOURCE_PREFIX = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}/providers/Microsoft.App"
APP_ID = f"{RESOURCE_PREFIX}/containerApps/{APP_NAME}"
ENV_ID = f"{RESOURCE_PREFIX}/managedEnvironments/{ENVIRONMENT}"
# The native Azure CLI extension successfully provisioned this standard
# resource with 2025-02-02-preview using PUT. Its PATCH update also reproduces
# ExpressSystemAssignedIdentityNotSupported. Use the same create-or-update
# operation against the VERIFIED EXISTING resource, without deleting it.
API_VERSION = "2025-02-02-preview"
DEPLOY_METHOD = "PUT"
REGISTRY_SECRET = "ghcr-pull-token"

VAULT_ENV = (
    "ENTRA_CLIENT_SECRET", "AZURE_OPENAI_API_KEY", "AZURE_SEARCH_QUERY_KEY",
    "AZURE_DOCUMENT_INTELLIGENCE_KEY", "AZURE_APPCONFIG_CONNECTION_STRING",
    "AZURE_LANGUAGE_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
)


def hosted_env(config):
    required = (
        "ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_ALLOWED_USER_OBJECT_ID",
        "AZURE_OPENAI_ENDPOINT", "AZURE_SEARCH_ENDPOINT",
        "ARGULEX_AZURE_DEPLOYMENT", "ARGULEX_AZURE_EMBEDDING_DEPLOYMENT",
        "AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT", "AZURE_LANGUAGE_ENDPOINT",
    )
    values = {name: (config.get(name) or "").strip() for name in required}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ValueError("Missing deployment setting names: " + ", ".join(missing))
    for name in required[:3]:
        try:
            UUID(values[name])
        except ValueError:
            raise ValueError("Invalid identity setting: " + name) from None
    if values["ARGULEX_AZURE_EMBEDDING_DEPLOYMENT"] != "text-embedding-3-small":
        raise ValueError("Unexpected embedding deployment; use the verified release.")
    for name in ("ARGULEX_GROQ_MODEL", "ARGULEX_OPENROUTER_MODEL"):
        value = (config.get(name) or "").strip()
        if value:
            values[name] = value
    values.update({
        "ARGULEX_HOSTED_MODE":"true", "ARGULEX_AUTH_ENABLED":"true",
        "ARGULEX_HOSTED_ORIGIN":ORIGIN, "ENTRA_REDIRECT_URI":ORIGIN+"/auth/callback",
        "ARGULEX_CORPUS_RELEASE":"/app/backend/corpora/us-appellate-v4-azure",
        "ARGULEX_VECTOR_SEARCH":"azure", "ARGULEX_KEYWORD_SEARCH":"azure",
        "ARGULEX_GENERATION_PROVIDER":"azure", "AZURE_KEY_VAULT_URL":VAULT,
        "ARGULEX_KEY_VAULT_AUTH":"managed", "ARGULEX_KEY_VAULT_SECRETS":",".join(VAULT_ENV),
        # Monitoring integration can be enabled separately after the hosted smoke test.
        "ARGULEX_TELEMETRY_ENABLED":"false",
    })
    return values


def validate_environment(resource):
    properties = resource.get("properties") or {}
    profiles = properties.get("workloadProfiles") or []
    expected_domain = ORIGIN.removeprefix("https://").split(".",1)[1]
    if (str(resource.get("id","")).casefold() != ENV_ID.casefold()
            or str(resource.get("location","")).replace(" ","").casefold() != "spaincentral"
            or properties.get("provisioningState") != "Succeeded"
            or properties.get("defaultDomain") != expected_domain
            or not any(p.get("name") == "Consumption" and p.get("workloadProfileType") == "Consumption"
                       for p in profiles)):
        raise ValueError("Unexpected environment: expected the existing Spain Central Consumption environment. No changes made.")


def validate_bootstrap(resource):
    properties = resource.get("properties") or {}
    config = properties.get("configuration") or {}
    template = properties.get("template") or {}
    containers = template.get("containers") or []
    identity = resource.get("identity") or {}
    environment = properties.get("environmentId") or properties.get("managedEnvironmentId")
    if (str(resource.get("id", "")).casefold() != APP_ID.casefold()
            or str(environment).casefold() != ENV_ID.casefold()
            or identity.get("type") != "SystemAssigned"
            or identity.get("principalId") != PRINCIPAL
            or properties.get("provisioningState") != "Succeeded"
            or properties.get("workloadProfileName") not in ("Consumption", None)
            or config.get("ingress") is not None):
        raise ValueError("Unexpected app, environment, identity, workload or ingress. No changes made.")
    if (len(containers) != 1 or containers[0].get("image") != BOOTSTRAP
            or config.get("registries") or config.get("secrets")):
        raise ValueError("The app is not an untouched bootstrap. Inspect its current revision and registry before updating.")
    return containers[0]["name"]


def deployment_payload(name, values, pull_token, tags=None):
    # This is a full, deliberate replacement of the verified bootstrap's
    # configuration and template. Keep its resource tags and assigned identity.
    return {"location":"spaincentral", "identity":{"type":"SystemAssigned"},
            "tags": tags or {}, "properties": {
        # Explicitly retain the existing standard environment and profile.
        # This is the standard Container Apps environment, not Express.
        "environmentId":ENV_ID,
        "workloadProfileName":"Consumption",
        "configuration": {
            "activeRevisionsMode":"Single",
            "secrets":[{"name": REGISTRY_SECRET, "value": pull_token}],
            "registries":[{"server":"ghcr.io", "username":"liteshperumalla",
                           "passwordSecretRef":REGISTRY_SECRET}],
        },
        "template": {
            "containers":[{
                "name":name, "image":IMAGE,
                "env":[{"name":key, "value":value} for key,value in values.items()],
                "resources":{"cpu":0.5, "memory":"1.0Gi"},
                "probes":[
                    {"type":"Startup","tcpSocket":{"port":8000},"initialDelaySeconds":1,
                     "periodSeconds":5,"timeoutSeconds":2,"failureThreshold":30},
                    {"type":"Readiness","tcpSocket":{"port":8000},"periodSeconds":5,
                     "timeoutSeconds":2,"failureThreshold":3},
                ],
            }],
            "scale":{"minReplicas":1,"maxReplicas":1},
        },
    }}


class DeploymentError(RuntimeError):
    pass


def arm_request(client, method, path, **kwargs):
    response = client.request(method, path, params={"api-version":API_VERSION}, **kwargs)
    if response.status_code not in (200, 201, 202, 204):
        # Never print the response, request, or secret-bearing exception.
        code = None
        try:
            value = response.json().get("error", {}).get("code")
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}",value):
                code = value
        except (ValueError, AttributeError):
            pass
        raise DeploymentError(f"Azure Resource Manager returned HTTP {response.status_code}"
                              + (f" ({code})." if code else "."))
    return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true",
                        help="Deploy to the existing bootstrap app, with no public ingress.")
    args = parser.parse_args()
    try:
        config = dotenv_values(Path(__file__).with_name(".env"),interpolate=False)
        values = hosted_env(config)
    except ValueError as error:
        parser.error(str(error))
    print("Target:", APP_NAME, "in", RESOURCE_GROUP, "/", ENVIRONMENT)
    print("Image:", IMAGE)
    print("Expected HTTPS origin:", ORIGIN)
    print(f"Managed Key Vault credentials: {len(VAULT_ENV)}; no credential values copied from .env.")
    print(f"Native create-or-update: {DEPLOY_METHOD} {API_VERSION}; existing Consumption app and system identity.")
    print("Test revision: 0.5 vCPU / 1 GiB, one replica, ingress disabled.")
    if not args.apply:
        print("Dry run only. Register the hosted Entra Web callback and confirm the Key Vault role first.")
        return
    from azure.identity import AzureCliCredential
    try:
        with closing(AzureCliCredential(process_timeout=15)) as credential:
            access = credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM, headers={"Authorization":"Bearer "+access},
                              timeout=60, follow_redirects=False) as client:
                environment = arm_request(client,"GET",ENV_ID).json()
                validate_environment(environment)
                resource = arm_request(client,"GET",APP_ID).json()
                name = validate_bootstrap(resource)
                token = getpass.getpass("GitHub classic PAT with read:packages only (hidden): ").strip()
                if not token.startswith("ghp_") or len(token) < 20:
                    raise DeploymentError("Use a GitHub classic personal access token with read:packages.")
                with httpx.Client(timeout=15, follow_redirects=False) as github:
                    response = github.get("https://api.github.com/user",
                                          headers={"Authorization":"Bearer "+token,
                                                   "Accept":"application/vnd.github+json"})
                    scopes = {scope.strip() for scope in response.headers.get("x-oauth-scopes","").split(",") if scope.strip()}
                    if (response.status_code != 200 or response.json().get("login","").lower() != "liteshperumalla"
                            or scopes != {"read:packages"}):
                        raise DeploymentError("GitHub must confirm the correct account and only read:packages scope.")
                # Only this existing, validated bootstrap is eligible. Never
                # delete, rename, or recreate an app as a fallback.
                response = arm_request(client,DEPLOY_METHOD,APP_ID,
                                       json=deployment_payload(name,values,token,resource.get("tags")))
                print(f"Create-or-update request accepted (HTTP {response.status_code}).")
                print("Verify that identity.principalId remains " + PRINCIPAL + ".")
                print("Check the new revision's provisioning and startup logs. Ingress is still disabled.")
    except (DeploymentError, ValueError) as error:
        # Only our deliberate bootstrap/validation errors should be surfaced.
        if isinstance(error, DeploymentError) or str(error).startswith(("Unexpected app,", "Unexpected environment:", "The app is not an untouched bootstrap.")):
            parser.error(str(error))
        parser.error("Deployment preflight failed. Check the app configuration and Azure CLI sign-in.")
    except Exception:
        parser.error("Deployment could not be verified. Check the Azure CLI identity, role assignment, networking and app revision status; do not retry blindly.")


if __name__ == "__main__":
    main()
