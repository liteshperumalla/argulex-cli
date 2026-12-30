import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI


class GroqConfigurationError(ValueError):
    pass


def create_groq_client() -> tuple[OpenAI, str]:
    load_dotenv(Path(__file__).with_name(".env"))
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise GroqConfigurationError("Set GROQ_API_KEY on the Argulex server.")

    model = os.getenv("ARGULEX_GROQ_MODEL", "").strip() or "openai/gpt-oss-20b"
    return OpenAI(
        api_key=key,
        base_url="https://api.groq.com/openai/v1",
        timeout=120.0,
        max_retries=0,
    ), model
