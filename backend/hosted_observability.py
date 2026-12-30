"""Audit the hosted pilot, optionally enable privacy-minimized Application Insights.

The read-only default performs no inference or public HTTP calls. An opt-in
configuration update is permitted only during the weekday operating window,
away from the start/stop boundaries.
"""
import argparse
import hmac
import re
import time
from contextlib import closing
from uuid import UUID

import httpx

from backend.activate_hosted import activation_payload, registry_token
from backend.deploy_hosted import (
    APP_ID, ARM, API_VERSION, DEPLOY_METHOD, ENV_ID, IMAGE, ORIGIN, PRINCIPAL,
    REGISTRY_SECRET, RESOURCE_GROUP, SUBSCRIPTION, VAULT, VAULT_ENV,
    DeploymentError, arm_request,
)
from backend.schedule_hosted import APP_API, is_open, now, ScheduleError, ZONE
from backend.schedule_hosted_logic import WORKFLOW_ID, LOGIC_API, inspect_workflow

INSIGHTS_ID = (
    f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}"
    "/providers/Microsoft.Insights/components/Argulex-Insights"
)
INSIGHTS_API = "2020-02-02"
TELEMETRY_FLAG = "ARGULEX_TELEMETRY_ENABLED"
ENV_NAME = "APPLICATIONINSIGHTS_CONNECTION_STRING"
SECRET_NAME = "applicationinsights-connection-string"
VAULT_SECRET_URI = VAULT.rstrip("/") + "/secrets/" + SECRET_NAME


def get_resource(client, path, version):
    response = client.get(path, params={"api-version": version})
    if response.status_code != 200:
        # Do not emit body, headers, or connection strings.
        raise DeploymentError(f"Azure GET {path.split('/')[-1]}: HTTP {response.status_code}.")
    return response.json()


def in_maintenance_window(moment):
    # Avoid racing the weekday scheduler at either boundary.
    local = moment.astimezone(ZONE)
    return is_open(local) and 10 * 60 + 15 <= local.hour * 60 + local.minute < 16 * 60 + 45


def connection_string(insights):
    if insights.get("id", "").casefold() != INSIGHTS_ID.casefold():
        raise DeploymentError("Application Insights resource does not match ArguLex-Insights.")
    p = insights.get("properties", {})
    if p.get("DisableLocalAuth", p.get("disableLocalAuth", False)):
        raise DeploymentError("Application Insights requires authenticated ingestion; the current image uses the existing connection-string exporter. Do not change security settings.")
    raw = p.get("ConnectionString", p.get("connectionString"))
    if not isinstance(raw, str) or len(raw) > 2048:
        raise DeploymentError("Application Insights connection string is missing.")
    fields = dict(item.split("=", 1) for item in raw.split(";") if "=" in item)
    try:
        UUID(fields["InstrumentationKey"])
    except (KeyError, ValueError):
        raise DeploymentError("Application Insights connection string is not valid.") from None
    # Restrict ingestion endpoints to Microsoft Azure; no alternate destination.
    endpoint = fields.get("IngestionEndpoint", "")
    if endpoint and (not endpoint.startswith("https://") or
                     not endpoint.rstrip("/").endswith(".applicationinsights.azure.com")):
        raise DeploymentError("Unexpected Application Insights ingestion endpoint.")
    return raw


def inspect_ingress_routing(properties, ingress):
    # In Single revision mode Azure routes to the sole active revision;
    # the API may omit weights or resolve latestRevision to a revision name.
    # Preserve HTTP transport, reject TCP, labels and unrelated revisions.
    transport = str(ingress.get("transport") or "auto").lower()
    if transport not in ("auto", "http", "http2"):
        raise DeploymentError("Unexpected non-HTTP ingress transport. No write is safe.")
    traffic = ingress.get("traffic")
    if traffic is None or traffic == []:
        return transport, "implicit"
    if not isinstance(traffic, list) or len(traffic) != 1 or not isinstance(traffic[0], dict):
        raise DeploymentError("Unexpected multiple or malformed ingress routes. No write is safe.")
    entry = traffic[0]
    current_revisions = {
        value for value in (properties.get("latestRevisionName"),
                            properties.get("latestReadyRevisionName")) if value
    }
    revision = entry.get("revisionName")
    if entry.get("label"):
        raise DeploymentError("Ingress uses an explicit revision label; no write is safe.")
    if entry.get("weight") != 100:
        raise DeploymentError("Single ingress route weight is not 100. No write is safe.")
    if revision and revision not in current_revisions:
        raise DeploymentError("Ingress targets a revision other than the reported latest/ready revision. No write is safe.")
    return transport, "explicit" if entry.get("latestRevision") is True or revision else "implicit"


def validate_image(image):
    if not isinstance(image, str) or not re.fullmatch(
        r"ghcr\.io/liteshperumalla/argulex-cloud@sha256:[a-f0-9]{64}", image
    ):
        raise DeploymentError("Use an immutable digest from the existing ArguLex GHCR package.")
    return image


def inspect_app(resource, *, expected_image=IMAGE):
    validate_image(expected_image)
    p = resource.get("properties", {})
    cfg = p.get("configuration") or {}
    template = p.get("template") or {}
    containers = template.get("containers") or []
    identity = resource.get("identity") or {}
    ingress = cfg.get("ingress") or {}
    scale = template.get("scale") or {}
    if (resource.get("id", "").casefold() != APP_ID.casefold()
            or (p.get("environmentId") or p.get("managedEnvironmentId") or "").casefold() != ENV_ID.casefold()
            or identity.get("type") != "SystemAssigned" or identity.get("principalId") != PRINCIPAL
            or p.get("workloadProfileName") != "Consumption"
            or cfg.get("activeRevisionsMode") != "Single"
            or ingress.get("external") is not True or ingress.get("allowInsecure") is not False
            or ingress.get("targetPort") != 8000
            or scale.get("minReplicas") != 0 or scale.get("maxReplicas") != 1
            or len(containers) != 1 or containers[0].get("image") != expected_image):
        raise DeploymentError("The app differs from the verified HTTPS, single-revision, pinned-image pilot. No write is safe.")
    env = containers[0].get("env") or []
    values = {item.get("name"): item for item in env}
    if len(env) != len(values):
        raise DeploymentError("Duplicate or unexpected runtime environment settings.")
    fixed = {"ARGULEX_HOSTED_MODE": "true", "ARGULEX_AUTH_ENABLED": "true",
             "ARGULEX_HOSTED_ORIGIN": ORIGIN, "ENTRA_REDIRECT_URI": ORIGIN + "/auth/callback",
             "ARGULEX_VECTOR_SEARCH": "azure", "ARGULEX_KEYWORD_SEARCH": "azure",
             "ARGULEX_CORPUS_RELEASE": "/app/backend/corpora/us-appellate-v4-azure",
             "ARGULEX_KEY_VAULT_AUTH": "managed", "AZURE_KEY_VAULT_URL": VAULT,
             "ARGULEX_KEY_VAULT_SECRETS": ",".join(VAULT_ENV)}
    if any(values.get(k, {}).get("value") != v for k, v in fixed.items()):
        raise DeploymentError("Hosted auth, corpus, or Key Vault settings differ. No write is safe.")
    # Full PUT is used only for the original narrowly scoped pilot. Refuse
    # additional configured features that the original payload would omit.
    if any(ingress.get(key) for key in ("customDomains", "ipSecurityRestrictions",
                                       "additionalPortMappings", "corsPolicy")):
        raise DeploymentError("Ingress has additional configured features; do not replace it with the pilot payload.")
    if any(template.get(key) for key in ("volumes", "initContainers", "serviceBinds")):
        raise DeploymentError("Additional workloads or volumes are configured.")
    if any(containers[0].get(key) for key in ("command", "args", "volumeMounts")):
        raise DeploymentError("Additional container overrides are configured.")
    transport, traffic_mode = inspect_ingress_routing(p, ingress)
    if (containers[0].get("resources", {}).get("cpu") != 0.5
            or containers[0].get("resources", {}).get("memory") != "1.0Gi"):
        raise DeploymentError("Unexpected container resources.")
    rules = scale.get("rules") or []
    if (len(rules) != 1 or rules[0].get("name") != "http-requests"
            or str((rules[0].get("http") or {}).get("metadata", {}).get("concurrentRequests")) != "10"):
        raise DeploymentError("Unexpected scale rules; do not replace them.")
    if (cfg.get("dapr") or {}).get("enabled"):
        raise DeploymentError("Dapr is configured; do not replace it.")
    regs = cfg.get("registries") or []
    if (len(regs) != 1 or regs[0].get("server") != "ghcr.io"
            or regs[0].get("username") != "liteshperumalla"
            or regs[0].get("passwordSecretRef") != REGISTRY_SECRET):
        raise DeploymentError("Unexpected registry configuration.")
    secret_entries = cfg.get("secrets") or []
    names = {item.get("name"): item for item in secret_entries}
    if len(names) != len(secret_entries) or set(names) not in ({REGISTRY_SECRET}, {REGISTRY_SECRET, SECRET_NAME}):
        raise DeploymentError("Unexpected Container App secret inventory.")
    telemetry_secret = names.get(SECRET_NAME)
    secret_mode = None
    if telemetry_secret is not None:
        if (telemetry_secret.get("keyVaultUrl") == VAULT_SECRET_URI
                and telemetry_secret.get("identity") == "system"):
            secret_mode = "key-vault-reference"
        elif not telemetry_secret.get("keyVaultUrl") and not telemetry_secret.get("identity"):
            secret_mode = "container-app-secret"
        else:
            raise DeploymentError("Unexpected monitoring secret reference.")
    flag = values.get(TELEMETRY_FLAG, {}).get("value")
    if flag == "false" and ENV_NAME not in values:
        enabled = False
    elif (flag == "true" and values.get(ENV_NAME, {}).get("secretRef") == SECRET_NAME
          and not values.get(ENV_NAME, {}).get("value") and secret_mode):
        enabled = True
    else:
        raise DeploymentError("Telemetry configuration differs from the supported deployment states.")
    # No runtime secrets are read from Key Vault here. The only new environment
    # entry will be a reference; all existing environment entries must be ordinary
    # settings from the original hosted configuration.
    original_values = {}
    for name, item in values.items():
        if name == ENV_NAME:
            continue
        if not isinstance(name, str) or not isinstance(item.get("value"), str) or item.get("secretRef"):
            raise DeploymentError("Unexpected environment reference; refusing full configuration replacement.")
        original_values[name] = item["value"]
    return {"enabled": enabled, "name": containers[0]["name"], "values": original_values,
            "tags": resource.get("tags") or {}, "revision": p.get("latestRevisionName"),
            "status": p.get("runningStatus", "Unknown"),
            "transport": transport, "traffic_mode": traffic_mode, "secret_mode": secret_mode,
            "image": expected_image}


def changed_payload(state, pull_token, *, enable, monitor_connection=None):
    values = dict(state["values"])
    values[TELEMETRY_FLAG] = "true" if enable else "false"
    data = activation_payload(state["name"], values, pull_token, state["tags"])
    data["properties"]["template"]["containers"][0]["image"] = validate_image(state.get("image", IMAGE))
    ingress = data["properties"]["configuration"]["ingress"]
    ingress["transport"] = state.get("transport", "auto")
    if state.get("traffic_mode") == "implicit":
        ingress.pop("traffic", None)
    if enable:
        if not isinstance(monitor_connection, str) or not monitor_connection.strip():
            raise DeploymentError("The verified monitoring connection string is required.")
        cfg = data["properties"]["configuration"]
        # ExpressKeyVaultSecretsNotSupported is returned by this app's ARM
        # provider. Keep the canonical Vault copy and use the same secure
        # Container Apps application-secret mechanism as the registry token.
        # Values exist only in the in-memory ARM payload, never as env literals.
        cfg["secrets"].append({"name": SECRET_NAME, "value": monitor_connection})
        data["properties"]["template"]["containers"][0]["env"].append(
            {"name": ENV_NAME, "secretRef": SECRET_NAME})
    return data


def seed_secret(credential, value):
    from azure.core.exceptions import ResourceNotFoundError
    from azure.keyvault.secrets import SecretClient
    with SecretClient(vault_url=VAULT, credential=credential, logging_enable=False,
                      retry_total=0, connection_timeout=5, read_timeout=15) as client:
        try:
            existing = client.get_secret(SECRET_NAME).value
        except ResourceNotFoundError:
            client.set_secret(SECRET_NAME, value)
            print("Created one Application Insights connection-string secret in existing Key Vault.")
            return
        if not isinstance(existing, str) or not hmac.compare_digest(existing.encode(), value.encode()):
            raise DeploymentError("The existing Insights vault secret differs. No secret rotation was performed.")
        print("Existing Application Insights vault secret matches.")


def audit(client, *, expected_image=IMAGE):
    app = get_resource(client, APP_ID, APP_API)
    state = inspect_app(app, expected_image=expected_image)
    workflow = get_resource(client, WORKFLOW_ID, LOGIC_API)
    location = workflow.get("location", "").replace(" ", "").lower()
    _, scheduler_state = inspect_workflow(workflow, location)
    insights = get_resource(client, INSIGHTS_ID, INSIGHTS_API)
    # Validate the component without outputting its connection string.
    connection_string(insights)
    print("Container App:", state["status"])
    print("Expected now:", "Running" if is_open(now()) else "Stopped")
    print("Scheduler:", scheduler_state, "(weekday Central time)")
    print("Container scale: 0–1 Consumption replicas; pinned image verified")
    print("Application Insights:", insights.get("name", "Argulex-Insights"), "(existing resource)")
    print("Hosted aggregate telemetry:", "configured" if state["enabled"] else "disabled")
    print("No public HTTP requests, model calls, or Azure writes performed by the audit.")
    return state, scheduler_state, insights


def update(client, credential, enable, *, expected_image=IMAGE):
    if not in_maintenance_window(now()):
        raise DeploymentError("Configuration updates are allowed only weekdays 10:15 AM–4:45 PM Central. The app is not started or changed outside those hours.")
    state, scheduler, insights = audit(client, expected_image=expected_image)
    if scheduler != "Enabled" or state["status"] != "Running":
        raise DeploymentError("The scheduler must be enabled and the app must be running in its normal window.")
    if state["enabled"] == enable:
        print("Requested configuration is already present. No update.")
        return
    monitor_connection = connection_string(insights) if enable else None
    if enable:
        seed_secret(credential, monitor_connection)
    # Adding the secretRef environment variable may create a new revision.
    # Preserve the private registry credential in memory; never log values.
    response = arm_request(client, "POST", APP_ID + "/listSecrets").json()
    secrets = response.get("value") or []
    token = registry_token({"value": [item for item in secrets if item.get("name") == REGISTRY_SECRET]})
    if enable and state["secret_mode"] == "container-app-secret":
        # A previous partial attempt may have left this named secret. Never
        # overwrite a different value silently.
        existing = [item.get("value") for item in secrets if item.get("name") == SECRET_NAME]
        if len(existing) != 1 or not isinstance(existing[0], str) or not hmac.compare_digest(existing[0].encode(), monitor_connection.encode()):
            raise DeploymentError("Existing Container App monitoring secret differs or could not be verified.")
    if not in_maintenance_window(now()):
        raise DeploymentError("Maintenance window ended. No Container App update was attempted.")
    payload = changed_payload(state, token, enable=enable, monitor_connection=monitor_connection)
    arm_request(client, DEPLOY_METHOD, APP_ID, json=payload)
    print("Azure accepted the configuration update; verifying persisted settings…", flush=True)
    for _ in range(60):
        time.sleep(5)
        resource = get_resource(client, APP_ID, APP_API)
        if resource.get("properties", {}).get("provisioningState") != "Succeeded":
            continue
        actual = inspect_app(resource, expected_image=expected_image)
        if actual["enabled"] == enable and (not enable or actual["secret_mode"] == "container-app-secret"):
            print("Verified hosted telemetry configuration:", "enabled" if enable else "disabled")
            if enable:
                print("Monitoring uses a Container Apps secret reference; canonical Key Vault copy retained.")
            print("Revision:", actual["revision"])
            print("Configuration is verified; actual metric ingestion and revision health still need testing.")
            return
    raise DeploymentError("Update submitted but verification timed out. Inspect Azure revision status before retrying.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--enable", action="store_true", help="Enable aggregate metrics during the operating window.")
    mode.add_argument("--disable", action="store_true", help="Disable aggregate metrics during the operating window.")
    parser.add_argument("--expected-image", default=IMAGE, help="Verified immutable GHCR image digest for the current release.")
    args = parser.parse_args()
    if (args.enable or args.disable) and not in_maintenance_window(now()):
        parser.error("Outside maintenance window (weekdays 10:15 AM–4:45 PM Central); no Azure changes made.")
    from azure.identity import AzureCliCredential
    try:
        with closing(AzureCliCredential(process_timeout=20)) as credential:
            token = credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM, headers={"Authorization": "Bearer " + token},
                              timeout=60, follow_redirects=False) as client:
                if args.enable or args.disable:
                    update(client, credential, args.enable, expected_image=args.expected_image)
                else:
                    audit(client, expected_image=args.expected_image)
    except (DeploymentError, ScheduleError) as error:
        parser.error(str(error))
    except Exception:
        parser.error("Hosted observability could not be verified. Check Azure CLI sign-in, RBAC, Key Vault and revision state; no secret details are displayed.")


if __name__ == "__main__":
    main()
