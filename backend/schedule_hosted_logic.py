"""Schedule the existing ArguLex app with a Consumption Logic App.

Dry run by default. No app deployment, registry credential, Key Vault access,
managed connectors, or dedicated compute is required.
"""
import argparse
import re
import time
from contextlib import closing
from datetime import datetime, timedelta

import httpx

from backend.schedule_hosted import (
    ACCOUNT_ID, APP_API, APP_ID, ARM, AUTO_API, DAYS, RG, SUBSCRIPTION,
    ScheduleError, ensure_role, is_open, next_run, now, validate_app,
)

LOGIC_API = "2019-05-01"
PROVIDER_API = "2021-04-01"
WORKFLOW = "argulex-weekday-scheduler"
WORKFLOW_ID = f"{RG}/providers/Microsoft.Logic/workflows/{WORKFLOW}"
TRIGGER_ID = f"{WORKFLOW_ID}/triggers/Recurrence"
TAGS = {"purpose": "argulex-weekday-availability", "scheduler": "logic-apps"}
TZ = "Central Standard Time"  # Windows time-zone ID, automatically handles CDT.
GET_URI = ARM + APP_ID + "?api-version=" + APP_API
AUTH = {"type": "ManagedServiceIdentity", "audience": ARM + "/"}
SECURE = {"secureData": {"properties": ["inputs", "outputs"]}}
# Composite expression evaluates actual local time, including weekday.
# Sunday is 0 and Saturday is 6 for Logic Apps dayOfWeek().
EXPECTED_EXPRESSION = (
    "@if(and(greaterOrEquals(dayOfWeek(outputs('Central_time')),1),"
    "lessOrEquals(dayOfWeek(outputs('Central_time')),5),"
    "greaterOrEquals(int(formatDateTime(outputs('Central_time'),'HH')),10),"
    "less(int(formatDateTime(outputs('Central_time'),'HH')),17)),"
    "'Running','Stopped')"
)
STATUS_EXPR = "body('Read_current_status')?['properties']?['runningStatus']"


def http_action(method, uri, after=None):
    return {"type": "Http", "runAfter": after or {},
            "inputs": {"method": method, "uri": uri, "authentication": dict(AUTH),
                       "retryPolicy": {"type": "fixed", "count": 2, "interval": "PT15S"}},
            "operationOptions": "DisableAsyncPattern",
            "runtimeConfiguration": SECURE}


def workflow_definition(start_time):
    # Disable HTTP asynchronous pattern: poll the app itself instead of the
    # subscription-level operationResults endpoint. The MI needs no broader RBAC.
    action_uri = (
        "@concat('" + ARM + APP_ID + "',"
        "if(equals(outputs('Expected_state'),'Running'),'/start','/stop'),"
        "'?api-version=" + APP_API + "')"
    )
    read = http_action("GET", GET_URI)
    return {
        "$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {},
        "triggers": {"Recurrence": {
            "type": "Recurrence",
            "recurrence": {
                "frequency": "Week", "interval": 1, "timeZone": TZ,
                "startTime": start_time,
                "schedule": {"weekDays": DAYS, "hours": [10, 17], "minutes": [0, 10]},
            },
            "runtimeConfiguration": {"concurrency": {"runs": 1}},
        }},
        "actions": {
            "Read_current_status": read,
            "Central_time": {"type": "Compose", "inputs":
                "@convertTimeZone(utcNow(),'UTC','Central Standard Time')",
                "runAfter": {"Read_current_status": ["Succeeded"]}},
            "Expected_state": {"type": "Compose", "inputs": EXPECTED_EXPRESSION,
                               "runAfter": {"Central_time": ["Succeeded"]}},
            "Reconcile": {
                "type": "If", "runAfter": {"Expected_state": ["Succeeded"]},
                "expression": "@not(equals(" + STATUS_EXPR + ",outputs('Expected_state')))",
                "else": {"actions": {}},
                "actions": {
                    "Change_state": http_action("POST", action_uri),
                    "Verify_state": {
                        "type": "Until",
                        "runAfter": {"Change_state": ["Succeeded"]},
                        "expression": "@equals(body('Read_new_status')?['properties']?['runningStatus'],outputs('Expected_state'))",
                        "limit": {"count": 12, "timeout": "PT3M"},
                        "operationOptions": "FailWhenLimitsReached",
                        "actions": {
                            "Wait_for_transition": {"type": "Wait", "inputs": {
                                "interval": {"count": 5, "unit": "Second"}}, "runAfter": {}},
                            "Read_new_status": http_action("GET", GET_URI, {"Wait_for_transition": ["Succeeded"]}),
                        },
                    },
                },
            },
        },
        "outputs": {},
    }


def api(client, method, path, version=LOGIC_API, *, missing=False, **kwargs):
    if not path.startswith("/") or path.startswith("//"):
        raise ScheduleError("Unexpected ARM path.")
    response = client.request(method, path, params={"api-version": version}, **kwargs)
    if missing and response.status_code == 404:
        return None
    if not 200 <= response.status_code < 300:
        code, detail = "", ""
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                error = parsed.get("error", parsed.get("Error", parsed))
                if isinstance(error, dict):
                    c = error.get("code", error.get("Code", ""))
                    if isinstance(c, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", c):
                        code = f" ({c})"
                    # Only expose a bounded diagnostic when creating the new,
                    # secret-free workflow. Never display resource bodies.
                    if method == "PUT" and path == WORKFLOW_ID:
                        msg = error.get("message", error.get("Message", ""))
                        if isinstance(msg, str):
                            msg = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "[redacted]", msg)
                            msg = re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[redacted]", msg)
                            detail = ": " + " ".join(msg.split())[:500]
        except ValueError:
            pass
        rid = response.headers.get("x-ms-request-id", "")
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", rid):
            detail += f" [Azure request ID: {rid}]"
        raise ScheduleError(f"{method} {path.split('/')[-1]}: HTTP {response.status_code}{code}{detail}")
    return response


def normalize_region(region):
    return region.replace(" ", "").lower()


def preflight(client, location):
    app = api(client, "GET", APP_ID, APP_API).json()
    print("Current hosted app:", validate_app(app))
    # Prevent competing schedulers if Automation was created after all.
    if api(client, "GET", ACCOUNT_ID, AUTO_API, missing=True) is not None:
        raise ScheduleError("An Automation account already exists. Inspect it before adding a second scheduler.")
    provider = api(client, "GET", f"/subscriptions/{SUBSCRIPTION}/providers/Microsoft.Logic", PROVIDER_API).json()
    if provider.get("registrationState") != "Registered":
        raise ScheduleError("Microsoft.Logic is not registered. Register it with az provider register first.")
    valid = {normalize_region(loc)
             for resource in provider.get("resourceTypes", [])
             if resource.get("resourceType", "").lower() == "workflows"
             for loc in resource.get("locations", [])}
    if valid and location not in valid:
        raise ScheduleError(f"Consumption Logic Apps workflows are not advertised in {location}. "
                            "Choose an allowed subscription region from the provider's workflow locations.")


def verify_definition(actual, expected):
    # Azure may populate additional metadata in a GET response. Compare all
    # security- and behavior-relevant fields, and reject unexpected actions.
    def compare(a, e, path="definition"):
        if isinstance(e, dict):
            if not isinstance(a, dict):
                raise ScheduleError(f"Workflow definition differs at {path}.")
            if path.endswith((".actions", ".triggers", ".else.actions")) and set(a) != set(e):
                raise ScheduleError(f"Unexpected workflows/actions at {path}.")
            for key, value in e.items():
                if key not in a:
                    raise ScheduleError(f"Workflow definition missing {path}.{key}.")
                compare(a[key], value, path + "." + key)
        elif isinstance(e, list):
            if not isinstance(a, list) or a != e:
                raise ScheduleError(f"Workflow definition differs at {path}.")
        elif a != e:
            raise ScheduleError(f"Workflow definition differs at {path}.")
    compare(actual, expected)


def inspect_workflow(resource, location):
    p = resource.get("properties", {})
    identity = resource.get("identity") or {}
    if (resource.get("id", "").casefold() != WORKFLOW_ID.casefold()
        or normalize_region(resource.get("location", "")) != location
        or any(resource.get("tags", {}).get(k) != v for k, v in TAGS.items())
        or identity.get("type") != "SystemAssigned"
        or not identity.get("principalId")
        or p.get("state") not in ("Enabled", "Disabled")
        or p.get("integrationServiceEnvironment") is not None
        or p.get("integrationAccount") is not None):
        raise ScheduleError("Existing resource differs from the dedicated Consumption Logic App.")
    definition = p.get("definition") or {}
    try:
        start = definition["triggers"]["Recurrence"]["recurrence"]["startTime"]
        start_at = datetime.fromisoformat(start)
        if start_at.tzinfo is not None or start_at > now().replace(tzinfo=None):
            raise ValueError("Unexpected recurrence start time.")
    except (TypeError, ValueError, KeyError):
        raise ScheduleError("Unexpected workflow recurrence start time.") from None
    verify_definition(definition, workflow_definition(start))
    return identity["principalId"], p["state"]


def ensure_workflow(client, location):
    old = api(client, "GET", WORKFLOW_ID, missing=True)
    if old is None:
        # A past anchor avoids skipping the first future weekly recurrence.
        # The workflow starts disabled and is enabled only after RBAC assignment.
        start = (now() - timedelta(days=8)).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        payload = {"location": location, "identity": {"type": "SystemAssigned"},
                   "tags": TAGS, "properties": {"state": "Disabled",
                   "definition": workflow_definition(start.isoformat()), "parameters": {}}}
        api(client, "PUT", WORKFLOW_ID, json=payload)
        print("Created a disabled Consumption Logic App; waiting for managed identity.", flush=True)
    for _ in range(60):
        result = api(client, "GET", WORKFLOW_ID, missing=True)
        if result is not None and (result.json().get("identity") or {}).get("principalId"):
            return inspect_workflow(result.json(), location)
        time.sleep(5)
    raise ScheduleError("Timed out waiting for Logic App managed identity.")


def recent_runs(client):
    r = api(client, "GET", WORKFLOW_ID + "/runs").json()
    return {run["name"]: run.get("properties", {}) for run in r.get("value", []) if "name" in run}


def run_and_verify(client, *, attempts=4, pause=5):
    # New role assignments may take a few minutes to propagate. Retry a
    # bounded number of fresh, clock-aware trigger runs rather than changing roles.
    for attempt in range(attempts):
        existing = set(recent_runs(client))
        api(client, "POST", TRIGGER_ID + "/run")
        print(f"Initial cloud verification run {attempt + 1}; waiting for completion…", flush=True)
        for _ in range(60):
            runs = recent_runs(client)
            new = [(name, prop) for name, prop in runs.items() if name not in existing]
            if new:
                name, prop = max(new, key=lambda item: item[1].get("startTime", ""))
                status = prop.get("status")
                if status == "Succeeded":
                    resource = api(client, "GET", APP_ID, APP_API).json()
                    current = validate_app(resource)
                    expected = "Running" if is_open(now()) else "Stopped"
                    if current == expected:
                        print(f"Verified workflow run {name}: Succeeded; hosted app: {current}.")
                        return
                    # Reconcile if a time boundary passed while verifying.
                    break
                if status in ("Failed", "Cancelled", "Aborted", "TimedOut", "Faulted"):
                    print(f"Verification run {name}: {status}; checking for RBAC propagation.", flush=True)
                    break
            time.sleep(pause)
        else:
            # Do not launch duplicates when a prior run might still execute.
            raise ScheduleError("Workflow verification did not finish; inspect Run history before retrying.")
        if attempt + 1 < attempts:
            time.sleep(30)
    raise ScheduleError("Cloud verification did not succeed. Inspect Logic App Run history, especially "
                        "Read_current_status or Change_state. Do not assume the schedule is working.")


def activate(client, location):
    preflight(client, location)
    principal, state = ensure_workflow(client, location)
    ensure_role(client, principal)
    if state == "Disabled":
        # Grant permissions before any recurring or verification run can start.
        api(client, "POST", WORKFLOW_ID + "/enable")
    for _ in range(24):
        latest = api(client, "GET", WORKFLOW_ID).json()
        verified_principal, status = inspect_workflow(latest, location)
        if verified_principal != principal:
            raise ScheduleError("Scheduler managed identity unexpectedly changed.")
        if status == "Enabled":
            break
        time.sleep(5)
    else:
        raise ScheduleError("Could not verify that the workflow is enabled.")
    print("Verified Logic App enabled, week recurrence and managed identity.", flush=True)
    run_and_verify(client)
    print("Schedule is active. Weekdays 10 AM–5 PM Central, with 10:10 AM and 5:10 PM safety checks.")
    print("Next scheduled start:", next_run(10, now()).strftime("%a %Y-%m-%d %I:%M %p %Z"))
    print("Next scheduled stop:", next_run(17, now()).strftime("%a %Y-%m-%d %I:%M %p %Z"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create and enable scheduler, reconcile current app state.")
    parser.add_argument("--location", default="spaincentral", help="An allowed region offering Consumption Logic Apps.")
    args = parser.parse_args()
    location = normalize_region(args.location)
    if not re.fullmatch(r"[a-z0-9]+", location):
        parser.error("Specify an Azure region name.")
    print(f"Target: {APP_ID}\nScheduler: {WORKFLOW} (Consumption, {location})")
    print("Monday–Friday 10 AM–5 PM Central (CST/CDT); safety checks at 10:10 AM and 5:10 PM.")
    print("Managed identity scoped to app read/start/stop only; no secrets or app redeployment.")
    if not args.apply:
        print("Dry run only. Register Microsoft.Logic, then repeat with --apply.")
        return
    from azure.identity import AzureCliCredential
    try:
        with closing(AzureCliCredential(process_timeout=20)) as credential:
            token = credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM, headers={"Authorization": "Bearer " + token},
                              timeout=60, follow_redirects=False) as client:
                activate(client, location)
    except ScheduleError as error:
        parser.error(str(error))
    except Exception:
        parser.error("Could not verify setup. Check Azure CLI login, resource policy, permissions, "
                     "and Logic App Run history. Do not assume the scheduler is active.")


if __name__ == "__main__":
    main()
