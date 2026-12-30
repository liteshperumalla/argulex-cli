"""Opt-in Azure Language review of one bounded, non-confidential text excerpt."""
import os
from collections import Counter
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

router = APIRouter()
MAX_TEXT = 5000
API_VERSION = "2024-11-01"
Task = Literal["pii", "entities"]


class LanguageReview(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    task: Task = "pii"
    consent: StrictBool = False


def _configuration():
    load_dotenv(Path(__file__).with_name(".env"))
    endpoint = os.getenv("AZURE_LANGUAGE_ENDPOINT", "").strip().rstrip("/")
    key = os.getenv("AZURE_LANGUAGE_KEY", "").strip()
    url = urlsplit(endpoint)
    if (
        not key or url.scheme != "https" or not url.hostname
        or not url.hostname.endswith(".cognitiveservices.azure.com")
        or url.netloc != url.hostname or url.path or url.query or url.fragment
    ):
        raise HTTPException(503, "Configure the Azure Language endpoint and resource key on the server.")
    return endpoint, key


def analyze_text(text, task, *, client=None):
    if not text.strip() or len(text) > MAX_TEXT:
        raise HTTPException(422, f"Enter 1–{MAX_TEXT} characters of non-confidential text.")
    if client is None:
        with httpx.Client(timeout=20, follow_redirects=False) as owned:
            return analyze_text(text, task, client=owned)
    endpoint, key = _configuration()
    kind = "PiiEntityRecognition" if task == "pii" else "EntityRecognition"
    try:
        response = client.post(
            endpoint + "/language/:analyze-text",
            params={"api-version": API_VERSION},
            headers={"Ocp-Apim-Subscription-Key": key},
            json={
                "kind": kind,
                "parameters": {"modelVersion": "latest", "loggingOptOut": True},
                "analysisInput": {"documents": [{"id": "1", "language": "en", "text": text}]},
            },
        )
        if response.status_code == 429:
            raise HTTPException(429, "Azure Language rate or usage limit reached. Try again later.")
        if response.status_code in (401, 403):
            raise HTTPException(503, "Azure Language authentication failed. Check the server configuration.")
        if response.status_code != 200:
            raise HTTPException(502, "Azure Language could not process the excerpt.")
        payload = response.json()
        if payload.get("kind") != kind + "Results":
            raise ValueError("Unexpected response kind")
        result = payload["results"]
        documents = result["documents"]
        if result.get("errors") or len(documents) != 1 or documents[0]["id"] != "1":
            raise ValueError("Incomplete result")
        document = documents[0]
        entities = document["entities"]
        output = {"task": task, "detected_count": len(entities), "model_version": result.get("modelVersion")}
        if task == "pii":
            # Do not return unmasked PII values from the provider's entity list.
            counts = Counter(e["category"] for e in entities)
            masked = document["redactedText"]
            if not isinstance(masked, str):
                raise ValueError("Missing masked excerpt")
            output.update(redacted_text=masked, categories=dict(counts))
        else:
            output["entities"] = [
                {"text": e["text"], "category": e["category"],
                 "type": e.get("type") or e.get("subcategory"),
                 "confidence": e.get("confidenceScore")}
                for e in entities
            ]
        return output
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        raise HTTPException(502, "Azure Language is unavailable or returned an invalid result.") from None


@router.post("/documents/language")
def review_language(review: LanguageReview):
    if not review.consent:
        raise HTTPException(422, "Explicitly authorize sending the selected text to Azure Language.")
    result = analyze_text(review.text, review.task)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
