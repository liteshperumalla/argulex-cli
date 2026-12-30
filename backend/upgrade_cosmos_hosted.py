"""Upgrade the existing authenticated ArguLex pilot to its tested Cosmos release.

Dry run by default. Uses the existing image repository, identity and app; never
starts the app, changes the scheduler, rotates secrets or creates new resources.
"""
import argparse
import hmac
import time
from contextlib import closing

import httpx

from backend.deploy_hosted import APP_ID, ARM, DEPLOY_METHOD, IMAGE, REGISTRY_SECRET, DeploymentError, arm_request
from backend.activate_hosted import registry_token
from backend.hosted_observability import (
    APP_API, SECRET_NAME, audit, changed_payload, connection_string, get_resource,
    in_maintenance_window, inspect_app, validate_image,
)
from backend.schedule_hosted import ScheduleError, now

COSMOS = {
    "ARGULEX_COSMOS_ENABLED": "true",
    "AZURE_COSMOS_ENDPOINT": "https://argulex-workspaces.documents.azure.com:443/",
}


def target_state(state, image, rollback):
    image = validate_image(image)
    if image == IMAGE:
        raise DeploymentError("Provide the newly built, immutable workspace image digest, not the original image.")
    if not state["enabled"] or state["secret_mode"] != "container-app-secret":
        raise DeploymentError("Expected the working Container Apps telemetry secret. No update is safe.")
    values = dict(state["values"])
    if rollback:
        if state["image"] != image or any(values.get(k) != v for k, v in COSMOS.items()):
            raise DeploymentError("Rollback requires the exact verified workspace release and its Cosmos settings.")
        for key in COSMOS:
            values.pop(key)
        return {**state, "image": IMAGE, "values": values}
    if state["image"] == image:
        if all(values.get(k) == v for k, v in COSMOS.items()):
            return state
        raise DeploymentError("New image already present with unexpected workspace settings.")
    if state["image"] != IMAGE or any(k in values for k in COSMOS):
        raise DeploymentError("Current image or workspace configuration differs from the original pilot.")
    return {**state, "image": image, "values": {**values, **COSMOS}}


def upgrade(client, image, *, apply=False, rollback=False):
    validate_image(image)
    if image == IMAGE:
        raise DeploymentError("Provide the newly built workspace image digest.")
    if apply and not in_maintenance_window(now()):
        raise DeploymentError("Outside maintenance window (weekdays 10:15 AM–4:45 PM Central). No changes made.")
    resource = get_resource(client, APP_ID, APP_API)
    actual_image = resource.get("properties", {}).get("template", {}).get("containers", [{}])[0].get("image")
    if actual_image not in (IMAGE, image):
        raise DeploymentError("Unexpected deployed image. No changes made.")
    state, scheduler, insights = audit(client, expected_image=actual_image)
    desired = target_state(state, image, rollback)
    print("Target image:", desired["image"])
    print("Cosmos research workspace:", "disabled (rollback)" if rollback else "enabled")
    print("Existing HTTPS, Entra, Key Vault, Insights, 0–1 replicas and scheduler retained.")
    if desired == state:
        print("Requested configuration is already present. No changes made.")
        return
    if not apply:
        print("Dry run only. Verify the local container build and registry digest before --apply.")
        return
    apply_verified_state(client, state, desired, scheduler, insights)


def apply_verified_state(client, state, desired, scheduler, insights):
    """Apply a preflight-validated release while retaining the verified pilot configuration."""
    if scheduler != "Enabled" or state["status"] != "Running":
        raise DeploymentError("App must be running with the existing weekday scheduler enabled.")
    if not in_maintenance_window(now()):
        raise DeploymentError("Maintenance window ended. No update attempted.")
    # Never disclose secret values; preserve the existing two secrets in memory.
    secrets = arm_request(client, "POST", APP_ID + "/listSecrets").json().get("value") or []
    if len(secrets) != 2 or {x.get("name") for x in secrets} != {REGISTRY_SECRET, SECRET_NAME}:
        raise DeploymentError("Unexpected Container Apps secret inventory.")
    pull_token = registry_token({"value": [x for x in secrets if x.get("name") == REGISTRY_SECRET]})
    monitor = next(x.get("value") for x in secrets if x.get("name") == SECRET_NAME)
    if not isinstance(monitor, str) or not hmac.compare_digest(monitor, connection_string(insights)):
        raise DeploymentError("Existing monitoring connection string could not be verified.")
    if not in_maintenance_window(now()):
        raise DeploymentError("Maintenance window ended. No update attempted.")
    payload = changed_payload(desired, pull_token, enable=True, monitor_connection=monitor)
    arm_request(client, DEPLOY_METHOD, APP_ID, json=payload)
    print("Azure accepted the upgrade; checking persisted configuration...", flush=True)
    for _ in range(60):
        time.sleep(5)
        actual = get_resource(client, APP_ID, APP_API)
        if actual.get("properties", {}).get("provisioningState") != "Succeeded":
            continue
        containers = actual["properties"].get("template", {}).get("containers") or []
        if len(containers) != 1 or containers[0].get("image") != desired["image"]:
            continue
        verified = inspect_app(actual, expected_image=desired["image"])
        if verified["values"] == desired["values"] and verified["enabled"]:
            print("Verified pinned image, release settings and existing hosted configuration.")
            print("Revision:", verified["revision"])
            print("Check revision health and perform signed-in feature smoke testing.")
            return
    raise DeploymentError("Configuration verification timed out. Inspect app/revision status before retrying.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="New GHCR workspace image pinned by sha256 digest.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", action="store_true", help="Restore original pinned image and remove only Cosmos environment settings.")
    args = parser.parse_args()
    from azure.identity import AzureCliCredential
    try:
        if args.apply and not in_maintenance_window(now()):
            raise DeploymentError("Outside maintenance window (weekdays 10:15 AM–4:45 PM Central). No changes made.")
        with closing(AzureCliCredential(process_timeout=20)) as credential:
            token = credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM, headers={"Authorization": "Bearer " + token},
                              timeout=60, follow_redirects=False) as client:
                upgrade(client, args.image, apply=args.apply, rollback=args.rollback)
    except (DeploymentError, ScheduleError) as error:
        parser.error(str(error))
    except Exception:
        parser.error("Unable to verify deployment. Check Azure CLI, registry and revision state; secret details are suppressed.")


if __name__ == "__main__":
    main()
