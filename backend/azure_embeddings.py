"""Azure-hosted embeddings using the existing Azure OpenAI resource."""
import asyncio
import math
from typing import Any

from llama_index.core.embeddings import BaseEmbedding
from openai import APIError, APIStatusError
from pydantic import PrivateAttr

from backend.embeddings import AZURE_DIMENSIONS, AZURE_MODEL, AzureEmbeddingError
from backend.providers import ProviderConfigurationError, create_azure_embedding_client


class AzureEmbedding(BaseEmbedding):
    dimensions: int
    deployment: str
    _client: Any = PrivateAttr()
    _prompt_tokens: int = PrivateAttr(default=0)

    @classmethod
    def from_manifest(cls, manifest, *, batch_size=16):
        try:
            client, deployment = create_azure_embedding_client()
        except (ProviderConfigurationError, ImportError, ValueError):
            raise AzureEmbeddingError(
                "Configure the Azure OpenAI endpoint, key and embedding deployment."
            ) from None
        try:
            if (
                deployment != manifest.get("embedding_deployment")
                or client.base_url.host != manifest.get("embedding_endpoint")
                or manifest.get("embedding_dimensions") not in AZURE_DIMENSIONS
                or manifest.get("embedding_model") != AZURE_MODEL
            ):
                raise AzureEmbeddingError(
                    "Azure embedding deployment, endpoint or dimensions do not match this index."
                )
            result = cls(
                model_name=AZURE_MODEL, dimensions=manifest["embedding_dimensions"],
                deployment=deployment, embed_batch_size=batch_size,
            )
            result._client = client
            return result
        except Exception:
            client.close()
            raise

    @property
    def prompt_tokens(self):
        return self._prompt_tokens

    def close(self):
        self._client.close()

    def _get_text_embeddings(self, texts):
        if not texts:
            return []
        try:
            response = self._client.embeddings.create(
                model=self.deployment, input=texts, dimensions=self.dimensions,
                encoding_format="float",
            )
        except APIStatusError as error:
            messages = {
                401: "Azure embedding authentication failed. Check the resource key.",
                403: "Azure embedding access denied. Check the resource permissions or network.",
                404: "Azure embedding deployment not found. Deploy text-embedding-3-small on this resource.",
                429: "Azure embedding rate limit reached. Resume indexing later or increase deployment TPM quota.",
            }
            raise AzureEmbeddingError(messages.get(
                error.status_code, f"Azure embedding request failed (HTTP {error.status_code})."
            )) from None
        except APIError:
            raise AzureEmbeddingError("Azure embedding service could not be reached. Retry later.") from None
        # Azure normally returns the underlying model name, not the deployment name.
        # Reject another model rather than silently mixing incompatible vectors.
        if response.model != "text-embedding-3-small" and not response.model.startswith("text-embedding-3-small-"):
            raise AzureEmbeddingError("Azure returned an unexpected embedding model.")
        self._prompt_tokens += response.usage.prompt_tokens
        rows = sorted(response.data, key=lambda item: item.index)
        if [item.index for item in rows] != list(range(len(texts))):
            raise AzureEmbeddingError("Azure returned an incomplete embedding batch.")
        vectors = [item.embedding for item in rows]
        if any(len(vector) != self.dimensions or not all(math.isfinite(x) for x in vector)
               or not any(vector) for vector in vectors):
            raise AzureEmbeddingError("Azure returned invalid embedding vectors.")
        return vectors

    def _get_text_embedding(self, text):
        return self._get_text_embeddings([text])[0]

    def _get_query_embedding(self, query):
        return self._get_text_embedding(query)

    async def _aget_query_embedding(self, query):
        return await asyncio.to_thread(self._get_query_embedding, query)

    async def _aget_text_embeddings(self, texts):
        return await asyncio.to_thread(self._get_text_embeddings, texts)
