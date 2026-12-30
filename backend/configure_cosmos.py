"""Configure an existing free-tier ArguLex Cosmos DB account without account keys."""
import argparse
import json
import re
import subprocess
from uuid import UUID

SUBSCRIPTION = "5d81b42c-ca91-4c68-bba6-6c571439c51c"
GROUP = "rg-Argulex"
ROLE = "00000000-0000-0000-0000-000000000002"
DATABASE = "argulex"
CONTAINER = "research"
TTL = 7776000


def az(*args):
    result = subprocess.run(["az", *args, "--only-show-errors", "-o", "json"],
                            capture_output=True, text=True, check=False, timeout=300)
    if result.returncode:
        raise ValueError(f"Azure CLI failed: {' '.join(args[:3])}. Check the resource and permissions.")
    return json.loads(result.stdout) if result.stdout.strip() else None


def validate_account(account):
    p = account.get("properties", {})
    locations = p.get("locations", [])
    if (account.get("kind") != "GlobalDocumentDB"
            or p.get("enableFreeTier") is not True
            or p.get("disableLocalAuth") is not True
            or p.get("capacity", {}).get("totalThroughputLimit") != 1000
            or len(locations) != 1
            or locations[0].get("locationName", "").replace(" ", "").lower() != "spaincentral"
            or locations[0].get("isZoneRedundant") is True
            or p.get("capabilities")
            or p.get("enableAnalyticalStorage") is True
            or p.get("provisioningState") != "Succeeded"):
        raise ValueError("Account must be provisioned Cosmos DB NoSQL, free tier, Spain Central only, "
                         "1,000 RU/s cap, key auth disabled, no analytical storage or zone redundancy.")
    if not re.fullmatch(r"https://[a-z0-9-]+\.documents\.azure\.com(?::443)?/?", p.get("documentEndpoint", "")):
        raise ValueError("Unexpected Cosmos DB endpoint.")


def validate_container(container, throughput):
    r = container["resource"]
    if (r.get("partitionKey", {}).get("paths") != ["/owner"] or r.get("defaultTtl") != TTL
            or throughput.get("resource", {}).get("throughput") != 400
            or throughput.get("resource", {}).get("autoscaleSettings")):
        raise ValueError("Existing container differs from /owner, 90-day TTL, manual 400 RU/s. No change made.")


def configure(name, apply):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,42}[a-z0-9]", name):
        raise ValueError("Provide a valid Cosmos DB account name.")
    account = az("account", "show")
    if account.get("id") != SUBSCRIPTION or account.get("name") != "Azure for Students":
        raise ValueError("Select the existing ArguLex Azure for Students subscription first.")
    full_id = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{GROUP}/providers/Microsoft.DocumentDB/databaseAccounts/{name}"
    account = az("resource", "show", "--ids", full_id)
    validate_account(account)
    principal = str(UUID(az("containerapp", "show", "-n", "argulex", "-g", GROUP,
                            "--query", "identity.principalId")))
    local_user = str(UUID(az("ad", "signed-in-user", "show", "--query", "id")))
    common = ("--account-name", name, "--resource-group", GROUP)
    db = (*common, "--database-name", DATABASE)
    scope = full_id + f"/dbs/{DATABASE}/colls/{CONTAINER}"
    role = full_id + "/sqlRoleDefinitions/" + ROLE
    print(f"Verified free-tier account: {name}; 1,000 RU/s cap; single region, keys disabled.")
    print(f"Target: {DATABASE}/{CONTAINER}; /owner, 400 RU/s, 90-day TTL.")
    print("Data contributor role restricted to research container for current Azure CLI user and app identity.")
    if not apply:
        print("Dry run only. Repeat with --apply to create/verify the database and role assignments.")
        return
    if not az("cosmosdb", "sql", "database", "exists", *common, "--name", DATABASE):
        az("cosmosdb", "sql", "database", "create", *common, "--name", DATABASE)
    if not az("cosmosdb", "sql", "container", "exists", *db, "--name", CONTAINER):
        az("cosmosdb", "sql", "container", "create", *db, "--name", CONTAINER,
           "--partition-key-path", "/owner", "--throughput", "400", "--ttl", str(TTL))
    validate_container(az("cosmosdb", "sql", "container", "show", *db, "--name", CONTAINER),
                       az("cosmosdb", "sql", "container", "throughput", "show", *db, "--name", CONTAINER))
    assignments = az("cosmosdb", "sql", "role", "assignment", "list", *common)
    for identity in {principal, local_user}:
        if not any(x.get("principalId") == identity and
                   x.get("scope", "").lower() == scope.lower() and
                   x.get("roleDefinitionId", "").lower() == role.lower() for x in assignments):
            az("cosmosdb", "sql", "role", "assignment", "create", *common,
               "--principal-id", identity, "--role-definition-id", ROLE, "--scope", scope)
    print("Configured and verified workspace container; role assignments may need time to propagate.")
    print("Set the following non-secret environment variables for local testing:")
    print("ARGULEX_COSMOS_ENABLED=true")
    print("AZURE_COSMOS_ENDPOINT=" + account["properties"]["documentEndpoint"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", default="argulex-workspaces")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        configure(args.account, args.apply)
    except (ValueError, OSError, KeyError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
