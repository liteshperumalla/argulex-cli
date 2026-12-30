import json
from pathlib import Path

LEGACY_MODEL = "nlpaueb/legal-bert-base-uncased"
RELEASE_MODEL = "Qwen/Qwen3-Embedding-0.6B"
AZURE_MODEL = "azure-openai/text-embedding-3-small"
AZURE_DIMENSIONS = (256, 512, 1024, 1536)
RELEASE_MODELS = {RELEASE_MODEL, AZURE_MODEL}


class AzureEmbeddingError(RuntimeError):
    """A sanitized Azure embedding error without inputs, credentials or provider responses."""

QWEN_QUERY = (
    "Instruct: Given a legal research question, retrieve passages from U.S. court opinions "
    "that directly support the answer.\nQuery: "
)


def load_embedder(model_name, *, device=None, batch_size=None, manifest=None):
    if model_name == AZURE_MODEL:
        from backend.azure_embeddings import AzureEmbedding

        if not manifest:
            raise ValueError("Azure embedding configuration must come from the index manifest.")
        return AzureEmbedding.from_manifest(manifest, batch_size=batch_size or 16)

    from llama_index.embeddings.huggingface import HuggingFaceEmbedding

    options = {}
    if model_name == RELEASE_MODEL:
        options = {
            "query_instruction": QWEN_QUERY,
            "text_instruction": "",
            "max_length": 512,
            "tokenizer_kwargs": {"padding_side": "left"},
        }
    if device is not None:
        options["device"] = device
    if batch_size is not None:
        options["embed_batch_size"] = batch_size
    return HuggingFaceEmbedding(model_name=model_name, **options)


def read_index_manifest(directory: Path):
    path = directory / "manifest.json"
    if path.is_file():
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("version") != 1 or manifest.get("embedding_model") not in {
            LEGACY_MODEL, *RELEASE_MODELS,
        }:
            raise ValueError(f"Unsupported index manifest at {path}")
        if manifest["embedding_model"] == AZURE_MODEL:
            if (
                manifest.get("index_backend") != "chroma"
                or manifest.get("embedding_dimensions") not in AZURE_DIMENSIONS
                or not isinstance(manifest.get("embedding_deployment"), str)
                or not manifest["embedding_deployment"]
                or not isinstance(manifest.get("embedding_endpoint"), str)
                or not manifest["embedding_endpoint"]
            ):
                raise ValueError(f"Invalid Azure embedding manifest at {path}")
        return manifest
    return None
