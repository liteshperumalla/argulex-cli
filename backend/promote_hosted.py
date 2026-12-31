"""Promote a tested GHCR candidate to the existing ArguLex pilot.

Dry-run first. Forward releases require a successful manual main-branch CI run
and its release receipt. Rollback uses the local, non-secret promotion record to
restore the previous digest. No new resources or Azure credentials in GitHub.
"""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from contextlib import closing
from pathlib import Path

import httpx
from fastapi import HTTPException

from backend.deploy_hosted import ARM, DeploymentError
from backend.hosted_observability import audit, in_maintenance_window, validate_image, get_resource
from backend.schedule_hosted import ScheduleError, now
from backend.upgrade_cosmos_hosted import COSMOS, apply_verified_state
from backend.upgrade_shields_hosted import KEYS, SAFETY_ID, SAFETY_API, validate_safety, verify_role, live_smoke

REPO = "liteshperumalla/argulex-cli"
WORKFLOW_ID = 475064572
WORKFLOW_PATH = ".github/workflows/argulex-cloud.yml"
ENDPOINT = "https://argulex-content-safety.cognitiveservices.azure.com"
RECORDS = Path("build/releases")
RUNTIME_STEPS = {
    "Build and test exact candidate",
    "Publish single-platform candidate and verify registry digest",
    "Upload release receipt",
}


def github(path):
    executable = shutil.which("gh")
    if not executable:
        raise DeploymentError("Install/authenticate GitHub CLI (gh) to verify the release.")
    try:
        result = subprocess.run([executable, "api", "--method", "GET", path],
                                capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise DeploymentError("GitHub release verification could not complete.") from None
    if result.returncode or len(result.stdout) > 2_000_000:
        raise DeploymentError("GitHub release verification failed. Check CLI authentication and repository access.")
    return result.stdout


def gh_json(path):
    try:
        return json.loads(github(path))
    except (ValueError, UnicodeError):
        raise DeploymentError("Unexpected GitHub release metadata.") from None


def positive_int(value):
    return type(value) is int and value > 0


def verify_run(run_id, run, jobs):
    attempt = run.get("run_attempt")
    commit = run.get("head_sha")
    if (not positive_int(run_id) or run.get("id") != run_id or not positive_int(attempt)
            or run.get("workflow_id") != WORKFLOW_ID or run.get("path") != WORKFLOW_PATH
            or (run.get("repository") or {}).get("full_name") != REPO
            or (run.get("head_repository") or {}).get("full_name") != REPO
            or run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main"
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)):
        raise DeploymentError("Expected a successful manual main-branch ArguLex publishing run.")
    publish = [job for job in jobs.get("jobs", []) if job.get("name") == "publish"]
    if len(publish) != 1 or publish[0].get("status") != "completed" or publish[0].get("conclusion") != "success":
        raise DeploymentError("The publish job did not succeed.")
    passed = {step.get("name") for step in publish[0].get("steps", [])
              if step.get("status") == "completed" and step.get("conclusion") == "success"}
    if not RUNTIME_STEPS <= passed:
        raise DeploymentError("The tested-build, registry and receipt steps did not all succeed.")
    return attempt, commit


def unpack_receipt(raw):
    if len(raw) > 16_384:
        raise DeploymentError("Release receipt is unexpectedly large.")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.namelist() != ["release.json"]:
                raise ValueError("Unexpected files")
            item = archive.getinfo("release.json")
            if item.file_size > 4096:
                raise ValueError("Unexpected receipt size")
            data = json.loads(archive.read(item))
    except (ValueError, KeyError, OSError, RuntimeError, zipfile.BadZipFile):
        raise DeploymentError("Invalid release receipt archive.") from None
    if not isinstance(data, dict):
        raise DeploymentError("Invalid release receipt object.")
    return data


def validate_receipt(receipt, run_id, attempt, commit):
    if (set(receipt) != {"repository","run_id","attempt","commit","image","tag","platform"}
            or receipt.get("repository") != REPO or not positive_int(receipt.get("run_id"))
            or receipt.get("run_id") != run_id or not positive_int(receipt.get("attempt"))
            or receipt.get("attempt") != attempt or receipt.get("commit") != commit
            or receipt.get("tag") != f"ci-{commit}-{run_id}-{attempt}"
            or receipt.get("platform") != "linux/amd64"):
        raise DeploymentError("Release receipt does not match the verified workflow run.")
    validate_image(receipt["image"])
    return receipt


def candidate(run_id):
    path = f"repos/{REPO}/actions/runs/{run_id}"
    run = gh_json(path)
    # Verify the attempt number before using it in another API path.
    attempt = run.get("run_attempt")
    if not positive_int(attempt):
        raise DeploymentError("Invalid GitHub workflow attempt.")
    jobs = gh_json(f"{path}/attempts/{attempt}/jobs?per_page=100")
    attempt, commit = verify_run(run_id, run, jobs)
    name = f"argulex-release-{run_id}-{attempt}"
    result = gh_json(f"{path}/artifacts?per_page=100")
    artifacts = [a for a in result.get("artifacts", []) if a.get("name") == name]
    if (len(artifacts) != 1 or artifacts[0].get("expired") is not False
            or not positive_int(artifacts[0].get("id"))
            or not positive_int(artifacts[0].get("size_in_bytes"))
            or artifacts[0]["size_in_bytes"] > 16_384):
        raise DeploymentError("The release receipt is missing, expired or invalid. Publish a new candidate.")
    raw = github(f"repos/{REPO}/actions/artifacts/{artifacts[0]['id']}/zip")
    return validate_receipt(unpack_receipt(raw), run_id, attempt, commit)


def target_state(state, before, after):
    validate_image(before)
    validate_image(after)
    values = state["values"]
    required = {**COSMOS, KEYS[0]: "true", KEYS[1]: ENDPOINT}
    if (state["image"] != before or not state["enabled"]
            or state["secret_mode"] != "container-app-secret"
            or any(values.get(k) != v for k,v in required.items())):
        raise DeploymentError("Expected the currently pinned app with Cosmos, Prompt Shields and monitoring enabled.")
    if before == after:
        raise DeploymentError("The target image is already the current image.")
    return {**state, "image": after}


def validate_record(record):
    if (not isinstance(record, dict) or set(record) != {"previous_image","release","prepared_at"}
            or not isinstance(record["release"], dict) or not isinstance(record["prepared_at"], str)):
        raise DeploymentError("Invalid local promotion record.")
    release = record["release"]
    if not positive_int(release.get("run_id")) or not positive_int(release.get("attempt")):
        raise DeploymentError("Invalid local promotion record.")
    commit = release.get("commit")
    if not isinstance(commit,str) or not re.fullmatch(r"[a-f0-9]{40}",commit):
        raise DeploymentError("Invalid local promotion record.")
    validate_receipt(release, release["run_id"], release["attempt"], commit)
    validate_image(record["previous_image"])
    if record["previous_image"] == release["image"]:
        raise DeploymentError("Invalid local promotion record.")
    return record


def write_record(record, directory=RECORDS):
    validate_record(record)
    release = record["release"]
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{release['run_id']}-{release['attempt']}.json"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(record,stream,indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise DeploymentError("Promotion record already exists. Audit the prior attempt; do not overwrite rollback history.") from None
    print("Rollback record saved before the Azure write:",path)
    return path


def promote(client, record, *, apply=False, rollback=False, allow_tested_spaincentral=False):
    validate_record(record)
    if apply and not in_maintenance_window(now()):
        raise DeploymentError("Outside maintenance window (weekdays 10:15 AM–4:45 PM Central). No Azure write.")
    before = record["previous_image"]
    after = record["release"]["image"]
    if rollback:
        before, after = after, before
    state,scheduler,insights = audit(client,expected_image=before)
    desired = target_state(state,before,after)
    if not rollback:
        endpoint,region = validate_safety(get_resource(client,SAFETY_ID,SAFETY_API),
                                          allow_tested_spaincentral=allow_tested_spaincentral)
        if endpoint != ENDPOINT:
            raise DeploymentError("Unexpected Content Safety endpoint.")
        verify_role(client)
        if region == "spaincentral":
            print("Spain Central pilot exception; fresh synthetic security checks required before promotion.")
    print("Operation:","rollback" if rollback else "promotion")
    print("Current image:",before)
    print("Target image:",after)
    print("All existing hosted configuration must remain unchanged.")
    if not apply:
        print("Dry run only. GitHub and Azure management-plane reads; no Azure writes or model calls.")
        return
    if scheduler != "Enabled" or state["status"] != "Running":
        raise DeploymentError("Expected an active scheduler and a running app.")
    if not rollback:
        live_smoke(ENDPOINT)
    # Re-audit just before the PUT so a changed revision/configuration is refused.
    fresh,new_scheduler,new_insights = audit(client,expected_image=before)
    if fresh != state or new_scheduler != scheduler or new_insights != insights:
        raise DeploymentError("Hosted state changed during preflight. No Azure update attempted.")
    if not rollback:
        write_record(record)
    apply_verified_state(client,state,desired,scheduler,insights)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-id",type=int,help="Successful manual GitHub publishing workflow run ID.")
    mode.add_argument("--rollback-record",type=Path,help="Saved local record of the previous promotion.")
    parser.add_argument("--expected-image",help="Currently deployed immutable digest for a forward promotion.")
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--allow-tested-spaincentral",action="store_true")
    args=parser.parse_args()
    try:
        if args.apply and not in_maintenance_window(now()):
            raise DeploymentError("Outside weekday maintenance window; no Azure changes made.")
        if args.rollback_record:
            if args.expected_image:
                raise DeploymentError("Rollback derives both images from the saved record.")
            if args.rollback_record.stat().st_size > 8192:
                raise DeploymentError("Unexpected rollback record size.")
            record=validate_record(json.loads(args.rollback_record.read_text()))
        else:
            if not positive_int(args.run_id) or not args.expected_image:
                raise DeploymentError("Forward promotion requires --run-id and --expected-image.")
            validate_image(args.expected_image)
            record={"previous_image":args.expected_image,"release":candidate(args.run_id),"prepared_at":now().isoformat()}
        from azure.identity import AzureCliCredential
        with closing(AzureCliCredential(process_timeout=20)) as credential:
            token=credential.get_token("https://management.azure.com/.default").token
            with httpx.Client(base_url=ARM,headers={"Authorization":"Bearer "+token},timeout=60,follow_redirects=False) as client:
                promote(client,record,apply=args.apply,rollback=bool(args.rollback_record),
                        allow_tested_spaincentral=args.allow_tested_spaincentral)
    except (DeploymentError,ScheduleError) as error:
        parser.error(str(error))
    except HTTPException as error:
        parser.error(str(error.detail))
    except Exception:
        parser.error("Unable to verify release promotion. Check GitHub CLI, Azure CLI and record; secret details suppressed.")


if __name__=="__main__":
    main()
