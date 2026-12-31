"""Export the verified hosted application into a fresh, private CI checkout.

No Git history, environment files, local indexes, user documents, or credentials
are copied. This command does not initialize Git or contact any remote service.
"""
import argparse
import tempfile
from pathlib import Path

from backend.prepare_container import ROOT, copy_file, stage_context

# Only the cloud-compatible test suite and its control-plane helpers.
ADMIN = (
    "prepare_container.py", "prepare_ci_repo.py", "activate_hosted.py",
    "configure_cosmos.py", "evaluate_retrieval.py", "evaluate_scope.py", "scope_benchmark.json",
    "deploy_hosted.py", "hosted_observability.py", "schedule_hosted.py",
    "schedule_hosted_logic.py", "seed_deployment_vault.py",
    "upgrade_cosmos_hosted.py", "upgrade_shields_hosted.py", "promote_hosted.py",
)
TESTS = (
    "test_activate_hosted", "test_azure_language", "test_azure_search",
    "test_azure_vectors", "test_blob_storage", "test_cosmos_workspace",
    "test_deploy_hosted", "test_document_intelligence", "test_entra_auth",
    "test_hosted", "test_hosted_observability", "test_key_vault", "test_main",
    "test_prompt_shields", "test_schedule_hosted", "test_schedule_hosted_logic",
    "test_seed_deployment_vault", "test_telemetry", "test_upgrade_cosmos_hosted",
    "test_upgrade_shields_hosted", "test_prepare_ci_repo", "test_promote_hosted", "test_research_scope",
)
CI_FILES = (".github/workflows/argulex-cloud.yml", "deploy/ci_build.sh", "deploy/CI-CD.md")

IGNORE = """# Local-only files. This checkout intentionally contains the public release.
.env
.env.*
!.env.example
*.pem
*.key
*.pfx
*.py[cod]
__pycache__/
.DS_Store
.venv/
venv/
build/
patches/
*.log
backend/corpora/*/index/chroma/
backend/corpora/*/index/.*log
"""


def export(output, root=ROOT):
    root = Path(root).resolve()
    output = Path(output).expanduser().resolve()
    if output == root or root in output.parents or output.exists():
        raise ValueError("Choose a new, non-existing directory outside the current project.")
    if not output.parent.is_dir():
        raise ValueError("The destination parent must already exist.")
    with tempfile.TemporaryDirectory(prefix=".argulex-ci-", dir=output.parent) as temporary:
        staged = Path(temporary) / "checkout"
        cases, passages = stage_context(staged, root=root)
        # Convert the existing safe Docker context to a source checkout.
        for name in ("Dockerfile", "requirements-cloud.txt", ".dockerignore"):
            target = staged / "deploy" / name
            target.parent.mkdir(exist_ok=True)
            (staged / name).rename(target)
        for name in (*ADMIN, *(test + ".py" for test in TESTS)):
            copy_file(root / "backend" / name, staged / "backend" / name)
        for name in CI_FILES:
            copy_file(root / name, staged / name)
        (staged / ".gitignore").write_text(IGNORE, encoding="utf-8")
        (staged / "README.md").write_text(
            "# ArguLex hosted pilot\n\n"
            "Private CI/CD checkout of the verified public-opinion release. "
            "See [CI/CD instructions](deploy/CI-CD.md).\n", encoding="utf-8"
        )
        if output.exists():
            raise ValueError("The destination appeared during export; nothing was overwritten.")
        staged.rename(output)
    return cases, passages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        cases, passages = export(args.output)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(f"Exported {cases:,} public opinions, {passages:,} passages, and {len(TESTS)} cloud test modules.")
    print(f"Review the private CI checkout at {args.output}. No remote contacted.")


if __name__ == "__main__":
    main()
