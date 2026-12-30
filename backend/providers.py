import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv
from openai import OpenAI

from backend.groq_client import create_groq_client

ProviderName = Literal["groq", "openrouter", "gemini", "gemini-pro", "azure"]

PROVIDERS = {
    "openrouter": (
        "OPENROUTER_API_KEY",
        "ARGULEX_OPENROUTER_MODEL",
        "google/gemma-4-31b-it:free",
        "https://openrouter.ai/api/v1",
    ),
    "gemini": (
        "GEMINI_API_KEY",
        "ARGULEX_GEMINI_MODEL",
        "gemini-3.5-flash-lite",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
    ),
    "gemini-pro": (
        "GEMINI_API_KEY",
        "ARGULEX_GEMINI_PRO_MODEL",
        "gemini-3.1-pro-preview",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
    ),
}


class ProviderConfigurationError(ValueError):
    pass


def select_provider(provider: ProviderName | None = None):
    load_dotenv(Path(__file__).with_name(".env"))
    selected = provider or os.getenv("ARGULEX_GENERATION_PROVIDER", "").strip().lower() or "groq"
    if selected not in ("groq", "azure") and selected not in PROVIDERS:
        raise ProviderConfigurationError(
            "Set ARGULEX_GENERATION_PROVIDER to groq, openrouter, gemini, gemini-pro, or azure."
        )
    return selected


def _create_azure_client(deployment_var, *, max_retries=0) -> tuple[OpenAI, str]:
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
    key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
    deployment = os.getenv(deployment_var, "").strip()
    if not endpoint or not key or not deployment:
        raise ProviderConfigurationError(
            "Set AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, and "
            f"{deployment_var} on the ArguLex server."
        )
    url = urlsplit(endpoint)
    allowed_suffixes = (".openai.azure.com", ".services.ai.azure.com")
    if (
        url.scheme != "https" or not url.hostname
        or not url.hostname.endswith(allowed_suffixes)
        or url.netloc != url.hostname or url.query or url.fragment
        or url.path.rstrip("/") not in ("", "/openai/v1")
    ):
        raise ProviderConfigurationError(
            "AZURE_OPENAI_ENDPOINT must be the HTTPS resource URL from Azure OpenAI or Foundry."
        )
    return OpenAI(
        api_key=key, base_url=f"https://{url.hostname}/openai/v1/",
        timeout=120.0, max_retries=max_retries,
    ), deployment


def create_azure_client() -> tuple[OpenAI, str]:
    return _create_azure_client("ARGULEX_AZURE_DEPLOYMENT")


def create_azure_embedding_client() -> tuple[OpenAI, str]:
    load_dotenv(Path(__file__).with_name(".env"))
    return _create_azure_client("ARGULEX_AZURE_EMBEDDING_DEPLOYMENT", max_retries=4)


def create_generation_client(provider: ProviderName | None = None) -> tuple[OpenAI, str]:
    selected = select_provider(provider)
    if selected == "groq":
        return create_groq_client()
    if selected == "azure":
        return create_azure_client()

    key_var, model_var, default_model, endpoint = PROVIDERS[selected]
    api_key = os.getenv(key_var, "").strip()
    if not api_key:
        raise ProviderConfigurationError(f"Set {key_var} on the ArguLex server.")
    model = os.getenv(model_var, "").strip() or default_model
    return OpenAI(api_key=api_key, base_url=endpoint, timeout=120.0, max_retries=0), model
