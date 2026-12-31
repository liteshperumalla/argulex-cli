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
