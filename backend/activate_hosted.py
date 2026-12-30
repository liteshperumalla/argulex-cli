"""Activate the verified, healthy ArguLex revision over HTTPS with scale-to-zero.

Uses the create-or-update PUT that succeeded for this standard Container App.
Dry run by default. The existing read-only GHCR pull secret is reused in memory
and never printed or written to disk. --close withdraws ingress and leaves min=0.
"""
import argparse
import re
from contextlib import closing
from pathlib import Path

import httpx
from dotenv import dotenv_values

from backend.deploy_hosted import (
    APP_ID, ENV_ID, PRINCIPAL, ORIGIN, IMAGE, ARM, API_VERSION, DEPLOY_METHOD,
    REGISTRY_SECRET, hosted_env, validate_environment, deployment_payload,
    arm_request, DeploymentError,
)


def verify_app(resource, expected_env, *, closing_ingress=False):
    prop = resource.get("properties") or {}
    cfg = prop.get("configuration") or {}
    identity = resource.get("identity") or {}
    template = prop.get("template") or {}
    containers = template.get("containers") or []
    environment = prop.get("environmentId") or prop.get("managedEnvironmentId")
    if (str(resource.get("id","")).casefold() != APP_ID.casefold()
            or str(environment).casefold() != ENV_ID.casefold()
            or identity.get("type") != "SystemAssigned" or identity.get("principalId") != PRINCIPAL
            or prop.get("provisioningState") != "Succeeded"
            or prop.get("workloadProfileName") != "Consumption"
            or cfg.get("activeRevisionsMode") != "Single"):
        raise DeploymentError("Unexpected app state, environment, identity or profile. No changes made.")
    if len(containers) != 1 or containers[0].get("image") != IMAGE:
        raise DeploymentError("The running container image does not match the verified ArguLex release.")
    container = containers[0]
    if not closing_ingress:
        actual_env = {item.get("name"):item.get("value") for item in container.get("env",[])}
        if actual_env != expected_env:
            raise DeploymentError("Hosted settings differ from the validated deployment. No public ingress enabled.")
        if cfg.get("ingress") is not None:
            raise DeploymentError("Ingress is already configured; inspect it before making further changes.")
    secrets = cfg.get("secrets") or []
    registries = cfg.get("registries") or []
    if ([item.get("name") for item in secrets] != [REGISTRY_SECRET] or
            len(registries) != 1 or registries[0].get("server") != "ghcr.io"
            or registries[0].get("username") != "liteshperumalla"
            or registries[0].get("passwordSecretRef") != REGISTRY_SECRET):
        raise DeploymentError("Registry configuration changed. Refusing to replace existing secrets.")
    revision = prop.get("latestRevisionName") or ""
    if not re.fullmatch(r"argulex--[a-z0-9-]+", revision):
        raise DeploymentError("The latest revision could not be identified.")
    return container["name"], revision


def verify_revision(revision):
    p=revision.get("properties") or {}
    if p.get("healthState") != "Healthy" or p.get("runningState") != "Running" or p.get("replicas",0) < 1:
        raise DeploymentError("ArguLex is not yet healthy and running. Ingress remains disabled.")


def registry_token(response):
    secrets = response.get("value") or []
    if len(secrets) != 1 or secrets[0].get("name") != REGISTRY_SECRET:
        raise DeploymentError("Unexpected secret inventory; no deployment update was sent.")
    value=secrets[0].get("value")
    if not isinstance(value,str) or not value.startswith("ghp_"):
        raise DeploymentError("Existing registry secret could not be recovered securely.")
    return value


def activation_payload(name, values, token, tags, *, close=False):
    payload=deployment_payload(name,values,token,tags)
    p=payload["properties"]
    p["template"]["scale"]={"minReplicas":0,"maxReplicas":1}
    if not close:
        p["configuration"]["ingress"]={
            "external":True, "targetPort":8000, "allowInsecure":False,
            "transport":"auto", "traffic":[{"latestRevision":True,"weight":100}],
        }
        p["template"]["scale"]["rules"]=[
            {"name":"http-requests","http":{"metadata":{"concurrentRequests":"10"}}}
        ]
    return payload


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true",help="Make the described change to the existing app.")
    parser.add_argument("--close",action="store_true",help="Disable ingress instead; retain zero minimum replicas.")
    args=parser.parse_args()
    try:
        values=hosted_env(dotenv_values(Path(__file__).with_name(".env"),interpolate=False))
    except ValueError as error:
        parser.error(str(error))
    print("Target:",ORIGIN)
    print("Action:", "Disable ingress" if args.close else "Enable public HTTPS ingress; Entra sign-in remains mandatory")
    print("Scale: 0–1 replicas, 0.5 vCPU / 1 GiB each.")
    print("Uses the existing GHCR registry secret in memory. No new secret or resource.")
    if not args.apply:
        print("Dry run only. Confirm the hosted Entra Web callback before activation.")
        return
    from azure.identity import AzureCliCredential
    try:
        with closing(AzureCliCredential(process_timeout=15)) as credential:
            access=credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM,headers={"Authorization":"Bearer "+access},
                              timeout=60,follow_redirects=False) as client:
                validate_environment(arm_request(client,"GET",ENV_ID).json())
                resource=arm_request(client,"GET",APP_ID).json()
                name, revision=verify_app(resource,values,closing_ingress=args.close)
                if not args.close:
                    verify_revision(arm_request(client,"GET",APP_ID+"/revisions/"+revision).json())
                token=registry_token(arm_request(client,"POST",APP_ID+"/listSecrets").json())
                payload=activation_payload(name,values,token,resource.get("tags"),close=args.close)
                result=arm_request(client,DEPLOY_METHOD,APP_ID,json=payload)
                print(f"Azure accepted the configuration update (HTTP {result.status_code}).")
                print("Verify ingress, identity and the revision before assuming the change is live.")
    except DeploymentError as error:
        parser.error(str(error))
    except Exception:
        parser.error("Activation could not be verified. Check permissions, the Azure revision and ingress state; do not retry blindly.")


if __name__=="__main__":
    main()
