"""Stage a secret-free cloud container context from the verified public corpus."""
import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE = "us-appellate-v4-azure"
RUNTIME = (
    "app_config.py", "authorities.py", "azure_embeddings.py", "azure_language.py",
    "azure_search.py", "azure_vectors.py", "blob_storage.py", "corpus_config.py",
    "cosmos_workspace.py",
    "document_intelligence.py", "embeddings.py", "entra_auth.py", "groq_client.py",
    "hybrid_search.py", "key_vault.py", "main.py", "opinions.py", "providers.py",
    "telemetry.py", "research.html", "documents.html", "prompt_shields.py", "research_scope.py",
)


def copy_file(source, destination):
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Missing or non-regular input: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def stage_context(output, root=ROOT):
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Output already exists. Choose a new directory; nothing was overwritten.")
    release = root / "backend" / "corpora" / RELEASE
    index = release / "index"
    manifest = json.loads((index / "manifest.json").read_text())
    receipt = json.loads((index / "azure-vector-ready.json").read_text())
    digest = manifest.get("passage_digest", "")
    if (
        manifest.get("embedding_model") != "azure-openai/text-embedding-3-small"
        or manifest.get("embedding_dimensions") != 512
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or receipt.get("passage_digest") != digest
        or receipt.get("dimensions") != 512
        or receipt.get("passage_count") != manifest.get("passage_count")
        or receipt.get("vector_index") != "argulex-" + RELEASE + "-vec-" + digest[:8]
        or receipt.get("keyword_index") != "argulex-" + manifest.get("keyword_release", "")
        or not re.fullmatch(r"[a-z0-9-]+\.search\.windows\.net", receipt.get("search_host", ""))
    ):
        raise ValueError("The verified cloud vector receipt does not match the selected release.")
    # Public court opinions only. Never copy an entire project, .env, local index,
    # model cache, virtual environment, credentials, or uploaded documents.
    source = release / "opinions"
    opinions = sorted(source.iterdir())
    if len(opinions) != manifest.get("case_count") or not opinions:
        raise ValueError("Opinion count differs from the release manifest.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".argulex-stage-", dir=output.parent) as temp:
        context = Path(temp) / "context"
        for name in RUNTIME:
            copy_file(root / "backend" / name, context / "backend" / name)
        for name in ("Dockerfile", "requirements-cloud.txt", ".dockerignore"):
            copy_file(root / "deploy" / name, context / name)
        target_release = context / "backend" / "corpora" / RELEASE
        for name in ("manifest.json", "azure-vector-ready.json"):
            copy_file(index / name, target_release / "index" / name)
        for case in opinions:
            if (case.is_symlink() or not case.is_dir()
                    or not re.fullmatch(r"[0-9]+", case.name)):
                raise ValueError("Unexpected directory in the public opinion release.")
            for name in ("data.json", "opinion.txt"):
                copy_file(case / name, target_release / "opinions" / case.name / name)
        if output.exists():
            raise ValueError("Output appeared during staging. Choose a new directory.")
        context.rename(output)
    return manifest["case_count"], manifest["passage_count"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("build/argulex-cloud"))
    args = parser.parse_args()
    try:
        cases, passages = stage_context(args.output)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(f"Staged {cases:,} public opinions, {passages:,} verified cloud passages in {args.output}.")
    print("No model weights, local vector database, environment files or API keys copied.")


if __name__ == "__main__":
    main()
