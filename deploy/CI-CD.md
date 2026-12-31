# ArguLex cloud delivery

This private checkout is exported from the existing project, using the same
public corpus that was verified against Azure AI Search. Neither the local
vector database nor credentials are included. Maintain the original full project
for ingestion and local experiments; synchronize only reviewed runtime, test, and
deployment sources into this checkout. Do not push the original checkout or
copy its Git history.

## Setup

1. Create an empty **private** repository named `liteshperumalla/argulex-cli`.
2. Review all exported files before committing; the opinion corpus contains
   public court decisions and associated metadata. Keep the repository private
   and subject to your intended data handling policy.
3. Push this checkout to that repository's main branch. CI runs on main pushes
   and pull requests, with read-only source access.
4. In the existing private **argulex-cloud** GitHub package settings, grant
   `argulex-cli` **Write** access under Manage Actions access. Do not change
   package visibility or add Azure credentials to GitHub.
5. Set GitHub Actions spending limits appropriately for the account. Workflows
   use one standard Linux runner, a 15 minute timeout, and no paid Azure calls.

## Release candidate

In Actions, select ArguLex cloud CI and delivery, choose Run workflow on main,
and enable Publish. This explicitly requested job builds the cloud container,
runs the offline suite, and publishes that same image to the existing package
using the short-lived GITHUB_TOKEN. The run summary contains the digest. No
Azure deployment is triggered. Cloud-only tests omit local Chroma ingestion
and embedding migration tests, which remain in the original project.

Review the candidate and the hosted health/configuration before a separate
approved Azure promotion during the existing weekday maintenance window.
Never deploy a mutable tag. Keep the previous pinned digest available for
rollback. The weekday scheduler, free-tier quotas and Key Vault are unchanged.


## Controlled Azure promotion and rollback

A successful manually dispatched publishing run on main writes a small release
receipt artifact (7-day retention). Review the run and obtain its numeric ID from
the Actions page. The local operator must have GitHub CLI read access and an
authenticated Azure CLI; no Azure credential is stored in the workflow.

From the original project, record the current image with:

```bash
CURRENT_IMAGE=$(az containerapp show --name argulex --resource-group rg-Argulex \
  --query 'properties.template.containers[0].image' -o tsv)
```

Supply the successful publish run ID, not a push/verify-only run:

```bash
../venv/bin/python -m backend.promote_hosted \
  --run-id "$RELEASE_RUN_ID" --expected-image "$CURRENT_IMAGE" \
  --allow-tested-spaincentral
```

After reviewing the dry run and confirming the weekday maintenance window,
repeat with `--apply`. The tool checks the exact successful manual workflow,
publish steps, release receipt, image digest, existing hosted configuration,
scheduler, and live synthetic Prompt Shields checks. It saves a local
non-secret rollback record in `build/releases/<run-id>-<attempt>.json` before
requesting the Azure image-only upgrade. A fresh audit refuses detected drift.
The existing Azure resources, scaling, identity and secrets are retained.

After promotion, verify the pinned image and revision health, sign in, and test
a public research question and saved workspace. A configuration-level success
is not itself an end-to-end health guarantee.

If rollback is needed, retain the local record and old GHCR image, then use:

```bash
../venv/bin/python -m backend.promote_hosted \
  --rollback-record build/releases/<run-id>-<attempt>.json
```

Review the rollback dry run, then add `--apply` during the maintenance window.
The previous immutable image is restored with the existing Cosmos, guardrail
and monitoring settings. Rollback does not require an unexpired GitHub artifact
or a live Prompt Shields API response. No automatic rollback or app start is
attempted; inspect the app state after any failure before retrying.

## Corpus coverage regression

Run `python -m backend.evaluate_scope` against the shipped public opinion metadata.
The benchmark exercises explicit unavailable authorities, future filing years,
unprovided documents, known aliases and ordinary issue questions. CI runs the
same checks offline, and verifies early abstentions do not call search, shields
or a model. The API emits `event: abstention` with a fixed reason, and the UI
prevents saving an abstained answer as completed research.

These are conservative scope checks, not an answerability classifier. An
unmatched name/citation can be a spelling or citation-format issue. Ambiguous
questions and ordinary issue searches still use retrieval; the checks do not
validate claim-level support or the currency of law. Compare retrieval and
review citations separately with the existing retrieval benchmark.
