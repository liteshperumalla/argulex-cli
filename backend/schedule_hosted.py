"""Schedule the hosted ArguLex pilot with Azure Automation (dry run by default)."""
import argparse
import re
import time
from contextlib import closing
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

import httpx

from backend.deploy_hosted import APP_ID, ARM, ENV_ID, PRINCIPAL, RESOURCE_GROUP, SUBSCRIPTION

APP_API = "2026-01-01"  # Dedicated POST start/stop operations, not app PATCH.
AUTO_API = "2024-10-23"
RBAC_API = "2022-04-01"
# Azure for Students has an Automation-specific regional allowlist (in
# addition to the subscription's Azure Policy allowed deployment regions).
STUDENT_REGIONS = {"eastus", "eastus2", "westus", "northeurope", "southeastasia", "japanwest2"}
ACCOUNT = "argulex-scheduler"
RUNBOOK = "ArguLexAvailability"
RG = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}"
ACCOUNT_ID = f"{RG}/providers/Microsoft.Automation/automationAccounts/{ACCOUNT}"
RUNBOOK_ID = f"{ACCOUNT_ID}/runbooks/{RUNBOOK}"
TAG = {"purpose": "argulex-weekday-availability"}
ZONE = ZoneInfo("America/Chicago")
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
# Install stop before start to reduce the risk of a partial setup.
SCHEDULES = {"ArguLexWeekdayStop": 17, "ArguLexWeekdayStart": 10}
ACTIONS = ["Microsoft.App/containerApps/read", "Microsoft.App/containerApps/start/action",
           "Microsoft.App/containerApps/stop/action"]
ROLE_ID = f"{RG}/providers/Microsoft.Authorization/roleDefinitions/{uuid5(NAMESPACE_URL, APP_ID + '/scheduler-role')}"


class ScheduleError(RuntimeError):
    pass


def now():
    return datetime.now(ZONE)


def is_open(moment):
    local = moment.astimezone(ZONE)
    return local.weekday() < 5 and 10 <= local.hour < 17


def next_run(hour, moment):
    local = moment.astimezone(ZONE)
    for offset in range(8):
        candidate = (local + timedelta(days=offset)).replace(
            hour=hour, minute=0, second=0, microsecond=0)
        if candidate.weekday() < 5 and candidate > local:
            return candidate
    raise AssertionError("No next weekday found")


def schedule_payload(name, hour, moment):
    first = next_run(hour, moment)
    if first - moment.astimezone(ZONE) < timedelta(minutes=6):
        raise ScheduleError("A schedule boundary is less than six minutes away. Rerun after it passes.")
    return {"name": name, "properties": {
        "description": "ArguLex weekday availability, US Central time",
        "frequency": "Week", "interval": 1, "timeZone": "America/Chicago",
        "startTime": first.isoformat(), "advancedSchedule": {"weekDays": DAYS},
    }}


def verify_schedule(data, hour):
    p = data.get("properties", {})
    try:
        next_time = datetime.fromisoformat(p["nextRun"].replace("Z", "+00:00")).astimezone(ZONE)
        valid = (p["isEnabled"] and p["frequency"] == "Week" and int(p["interval"]) == 1
                 and p["timeZone"] in ("America/Chicago", "Central Standard Time", "US/Central")
                 and {d.casefold() for d in p["advancedSchedule"]["weekDays"]} ==
                 {d.casefold() for d in DAYS}
                 and next_time.weekday() < 5 and (next_time.hour, next_time.minute) == (hour, 0))
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ScheduleError("Existing schedule differs from the requested weekday Central-time schedule.")
    return next_time


def runbook_content():
    # Both schedules reconcile against the actual Central clock. A delayed
    # start/stop job will never deliberately switch to the wrong time window.
    return r'''$ErrorActionPreference = "Stop"
$zone = [System.TimeZoneInfo]::FindSystemTimeZoneById("Central Standard Time")
function Get-TargetStatus {
    $local = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $zone)
    if ($local.DayOfWeek.ToString() -notin @("Saturday", "Sunday") -and $local.Hour -ge 10 -and $local.Hour -lt 17) {
        return "Running"
    }
    return "Stopped"
}
$base = "https://management.azure.com__APP_ID__"
$api = "?api-version=__APP_API__"
$token = Invoke-RestMethod -Method Get -Uri ($env:IDENTITY_ENDPOINT + "?resource=https://management.azure.com/") -Headers @{
    "X-IDENTITY-HEADER" = $env:IDENTITY_HEADER
    "Metadata" = "True"
}
$headers = @{ Authorization = "Bearer " + $token.access_token }
for ($attempt = 0; $attempt -lt 5; $attempt++) {
    try {
        $target = Get-TargetStatus
        $current = (Invoke-RestMethod -Method Get -Uri ($base + $api) -Headers $headers).properties.runningStatus
        if ($current -eq $target) {
            Write-Output ("ArguLex verified " + $target)
            return
        }
        if ($target -eq "Running") { $action = "start" } else { $action = "stop" }
        # Suppress the ARM body; never emit credentials or app configuration.
        $null = Invoke-RestMethod -Method Post -Uri ($base + "/" + $action + $api) -Headers $headers
        for ($i = 0; $i -lt 12; $i++) {
            Start-Sleep -Seconds 5
            $state = (Invoke-RestMethod -Method Get -Uri ($base + $api) -Headers $headers).properties.runningStatus
            if ($state -eq $target -and $target -eq (Get-TargetStatus)) {
                Write-Output ("ArguLex verified " + $target)
                return
            }
        }
    } catch {
        $status = 0
        if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
        if ($status -notin @(0,403,409,429,500,502,503,504)) {
            throw ("ArguLex ARM operation failed: HTTP " + $status)
        }
        Write-Output ("Transient ARM failure: HTTP " + $status)
    }
    Start-Sleep -Seconds 15
}
throw "Could not verify ArguLex running status."
'''.replace("__APP_ID__", APP_ID).replace("__APP_API__", APP_API)


def request(client, method, path, version=AUTO_API, missing=False, **kwargs):
    # All bearer-authenticated requests are restricted to Azure ARM.
    if not path.startswith("/") or path.startswith("//"):
        raise ScheduleError("Unexpected ARM path.")
    response = client.request(method, path, params={"api-version": version}, **kwargs)
    if missing and response.status_code == 404:
        return None
    if not 200 <= response.status_code < 300:
        code = ""
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                error = body.get("error", body.get("Error", body))
                if isinstance(error, dict):
                    value = error.get("code", error.get("Code", ""))
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
                        code = f" ({value})"
                    # Account creation carries no application secrets. Expose the
                    # service error there, not arbitrary app/resource responses.
                    if method == "PUT" and path == ACCOUNT_ID:
                        message = error.get("message", error.get("Message", ""))
                        if isinstance(message, str):
                            message = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "[redacted]", message)
                            message = re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
                                             "[redacted]", message)
                            detail = ": " + " ".join(message.split())[:500] if message.strip() else ""
        except ValueError:
            pass
        error_id = response.headers.get("x-ms-request-id", "")
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", error_id):
            detail += f" [Azure request ID: {error_id}]"
        raise ScheduleError(f"{method} {path.split('/')[-1]}: HTTP {response.status_code}{code}{detail}")
    return response


def wait_for(client, path, predicate, *, version=AUTO_API, attempts=60, pause=5):
    for _ in range(attempts):
        data = request(client, "GET", path, version, missing=True)
        if data is not None:
            obj = data.json()
            if predicate(obj):
                return obj
        time.sleep(pause)
    raise ScheduleError(f"Timed out verifying {path.split('/')[-1]}. Inspect the Azure resource before retrying.")


def validate_app(app):
    p = app.get("properties", {})
    if (app.get("id", "").casefold() != APP_ID.casefold()
        or (p.get("environmentId") or p.get("managedEnvironmentId") or "").casefold() != ENV_ID.casefold()
        or app.get("identity", {}).get("principalId") != PRINCIPAL
        or p.get("workloadProfileName") != "Consumption"):
        raise ScheduleError("Target app, environment, identity, or Consumption profile differs from the verified hosted deployment.")
    if p.get("runningStatus") not in ("Running", "Stopped"):
        raise ScheduleError("Container Apps start/stop status is unavailable or transitional.")
    if not (p.get("configuration", {}).get("ingress") or {}).get("external"):
        print("Warning: HTTPS ingress is not enabled. Scheduling does not enable ingress.")
    if p.get("template", {}).get("scale", {}).get("minReplicas") != 0:
        print("Warning: minReplicas is not 0. The scheduler does not alter the scaling configuration.")
    return p["runningStatus"]


def ensure_account(client, location):
    current = request(client, "GET", ACCOUNT_ID, missing=True)
    if current is None:
        request(client, "PUT", ACCOUNT_ID, json={"name": ACCOUNT, "location": location,
            "tags": TAG, "identity": {"type": "SystemAssigned"}, "properties": {
                "sku": {"name": "Basic"}, "disableLocalAuth": True}})
    account = wait_for(client, ACCOUNT_ID, lambda x: bool(x.get("identity", {}).get("principalId")))
    if (account.get("tags", {}).get("purpose") != TAG["purpose"]
        or account.get("identity", {}).get("type") != "SystemAssigned"
        or account.get("properties", {}).get("sku", {}).get("name", "").lower() != "basic"
        or account.get("location", "").replace(" ", "").lower() != location):
        raise ScheduleError("Existing Automation account does not match this dedicated Basic account.")
    return account["identity"]["principalId"]


def ensure_role(client, principal):
    permission = {"actions": ACTIONS, "notActions": [], "dataActions": [], "notDataActions": []}
    desired = {"roleName": "ArguLex Availability Scheduler", "type": "CustomRole",
               "description": "Read, start and stop ArguLex only; assignment scoped to the app.",
               "assignableScopes": [RG], "permissions": [permission]}
    current = request(client, "GET", ROLE_ID, RBAC_API, missing=True)
    if current is None:
        current = request(client, "PUT", ROLE_ID, RBAC_API, json={"properties": desired})
    role = current.json()
    p = role["properties"]
    if (p.get("roleName") != desired["roleName"] or
        {v.casefold() for v in p.get("assignableScopes", [])} != {RG.casefold()} or
        len(p.get("permissions", [])) != 1 or
        {v.casefold() for v in p["permissions"][0].get("actions", [])} != {v.casefold() for v in ACTIONS}
        or any(p["permissions"][0].get(key) for key in ("dataActions", "notActions", "notDataActions"))):
        raise ScheduleError("Existing scheduler role has unexpected permissions.")
    assignment = f"{APP_ID}/providers/Microsoft.Authorization/roleAssignments/{uuid5(NAMESPACE_URL, APP_ID + principal + '/scheduler')}"
    properties = {"principalId": principal, "roleDefinitionId": role["id"], "principalType": "ServicePrincipal"}
    current = request(client, "GET", assignment, RBAC_API, missing=True)
    if current is None:
        request(client, "PUT", assignment, RBAC_API, json={"properties": properties})
    print("Scheduler identity assigned only read/start/stop on the ArguLex app.")


def ensure_runbook(client, location):
    old = request(client, "GET", RUNBOOK_ID, missing=True)
    if old is None:
        request(client, "PUT", RUNBOOK_ID, json={"name": RUNBOOK, "location": location,
            "properties": {"description": "Reconcile ArguLex against weekday Central operating hours.",
                           "runbookType": "PowerShell", "logProgress": False, "logVerbose": False}})
    elif old.json().get("properties", {}).get("state") == "Published":
        published = request(client, "GET", RUNBOOK_ID + "/content")
        if published.text.strip() != runbook_content().strip():
            raise ScheduleError("Existing published runbook differs. Inspect it before editing.")
        return
    request(client, "PUT", RUNBOOK_ID + "/draft/content", content=runbook_content().encode("utf-8"),
            headers={"Content-Type": "text/plain"})
    # The content PUT is asynchronous. Read the draft before publication.
    for _ in range(60):
        draft = request(client, "GET", RUNBOOK_ID + "/draft/content", missing=True)
        if draft is not None and draft.text.strip() == runbook_content().strip():
            break
        time.sleep(5)
    else:
        raise ScheduleError("Draft content did not settle.")
    request(client, "POST", RUNBOOK_ID + "/publish")
    wait_for(client, RUNBOOK_ID, lambda x: x.get("properties", {}).get("state") == "Published")


def ensure_schedules(client):
    for name, hour in SCHEDULES.items():
        path = ACCOUNT_ID + "/schedules/" + name
        old = request(client, "GET", path, missing=True)
        if old is None:
            old = request(client, "PUT", path, json=schedule_payload(name, hour, now()))
        first = verify_schedule(old.json(), hour)
        # Reuse the existing link; avoid duplicate runbook launches on retry.
        link = ACCOUNT_ID + "/jobSchedules/" + str(uuid5(NAMESPACE_URL, ACCOUNT_ID + "/" + name))
        existing = request(client, "GET", link, missing=True)
        if existing is None:
            existing = request(client, "PUT", link, json={"properties": {
                "runbook": {"name": RUNBOOK}, "schedule": {"name": name}, "parameters": {}}})
        p = existing.json()["properties"]
        if (p["runbook"]["name"].casefold() != RUNBOOK.casefold()
                or p["schedule"]["name"].casefold() != name.casefold()
                or p.get("parameters") or p.get("runOn")):
            raise ScheduleError("Unexpected runbook/schedule association.")
        print(f"Verified {name}: next run {first:%a %Y-%m-%d %I:%M %p %Z}")


def sync_now(client):
    job = ACCOUNT_ID + "/jobs/" + str(uuid4())
    request(client, "PUT", job, json={"properties": {"runbook": {"name": RUNBOOK}, "parameters": {}}})
    print("Started a cloud runbook to reconcile the current time. Waiting for the result…", flush=True)
    def completed(obj):
        status = obj.get("properties", {}).get("status")
        if status in ("Failed", "Stopped", "Suspended"):
            raise ScheduleError(f"Initial runbook job {status}; inspect Automation Jobs. Schedules may already exist.")
        return status == "Completed"
    wait_for(client, job, completed, attempts=120, pause=5)
    state = validate_app(request(client, "GET", APP_ID, APP_API).json())
    expected = "Running" if is_open(now()) else "Stopped"
    if state != expected:
        raise ScheduleError(f"Expected {expected}, but Azure reported {state}. Check current job output.")
    print(f"Verified initial hosted app state: {state}. Future schedules run in Azure without your Mac.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create the scheduler and reconcile current app state.")
    parser.add_argument("--location", default="northeurope",
                        help="Azure for Students Automation location (default North Europe).")
    args = parser.parse_args()
    location = args.location.replace(" ", "").lower()
    if location not in STUDENT_REGIONS:
        parser.error("Azure for Students Automation supports only: " + ", ".join(sorted(STUDENT_REGIONS))
                     + ". The subscription's own region policy must also allow the chosen region.")
    print(f"Target: {APP_ID}\nAutomation: {ACCOUNT} (Basic, {location})")
    print("Monday–Friday 10 AM–5 PM America/Chicago (CST/CDT); stopped otherwise.")
    print("Two scheduled jobs per weekday; managed identity; no secret access, no app redeploy.")
    if not args.apply:
        print("Dry run only. Register Microsoft.Automation, then repeat with --apply.")
        return
    from azure.identity import AzureCliCredential
    try:
        with closing(AzureCliCredential(process_timeout=20)) as credential:
            token = credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM, headers={"Authorization": "Bearer " + token},
                              timeout=60, follow_redirects=False) as client:
                state = validate_app(request(client, "GET", APP_ID, APP_API).json())
                print(f"Current hosted app: {state}")
                principal = ensure_account(client, location)
                ensure_role(client, principal)
                ensure_runbook(client, location)
                ensure_schedules(client)
                sync_now(client)
    except ScheduleError as error:
        parser.error(str(error))
    except Exception:
        parser.error("Could not verify setup. Check Azure CLI login, permissions, provider registration and Automation account; do not assume the schedule is active.")


if __name__ == "__main__":
    main()
