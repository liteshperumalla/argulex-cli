"""Bounded PDF extraction for a local research workspace."""
import base64
import io
import os
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pypdf import PdfReader
from starlette.concurrency import run_in_threadpool

router = APIRouter()
MAX_BYTES = 4_000_000
LOCAL_MAX_PAGES = 30
AZURE_MAX_PAGES = 2
API_VERSION = "2024-11-30"


class DocumentError(Exception):
    def __init__(self, detail, status=422):
        super().__init__(detail)
        self.status = status


def _read_pdf(data):
    if not data.startswith(b"%PDF-"):
        raise DocumentError("Choose a valid PDF file.")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise DocumentError("Password-protected PDFs are not supported.")
        count = len(reader.pages)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("This PDF could not be read.") from None
    if not 1 <= count <= LOCAL_MAX_PAGES:
        raise DocumentError(f"Choose a PDF with 1–{LOCAL_MAX_PAGES} pages.")
    return reader, count


def _configuration():
    load_dotenv(Path(__file__).with_name(".env"))
    endpoint = os.getenv("AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT", "").strip().rstrip("/")
    key = os.getenv("AZURE_DOCUMENT_INTELLIGENCE_KEY", "").strip()
    parsed = urlsplit(endpoint)
    if (
        not key or parsed.scheme != "https" or not parsed.hostname
        or not parsed.hostname.endswith(".cognitiveservices.azure.com")
        or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment
    ):
        raise DocumentError("Configure the Azure Document Intelligence resource endpoint and key on the server.", 503)
    return endpoint, key


def _checked(response):
    if response.status_code == 429:
        raise DocumentError("Azure Document Intelligence rate or usage limit reached. Try local extraction or wait.", 429)
    if response.status_code in (401, 403):
        raise DocumentError("Azure Document Intelligence authentication failed. Check the server configuration.", 503)
    if response.status_code >= 400:
        raise DocumentError("Azure Document Intelligence could not process this document.", 502)
    return response


def azure_extract(data, count, *, client=None):
    endpoint, key = _configuration()
    headers = {"Ocp-Apim-Subscription-Key": key}
    url = endpoint + "/documentintelligence/documentModels/prebuilt-layout:analyze"
    if client is None:
        with httpx.Client(timeout=20, follow_redirects=False) as owned:
            return azure_extract(data, count, client=owned)
    try:
        submitted = _checked(client.post(
            url, headers=headers,
            params={"_overload": "analyzeDocument", "api-version": API_VERSION, "pages": f"1-{count}" if count > 1 else "1"},
            json={"base64Source": base64.b64encode(data).decode("ascii")},
        ))
        operation = submitted.headers.get("Operation-Location", "")
        prefix = endpoint + "/documentintelligence/documentModels/prebuilt-layout/analyzeResults/"
        if submitted.status_code != 202 or not operation.startswith(prefix):
            raise DocumentError("Azure returned an invalid analysis operation.", 502)
        deadline = time.monotonic() + 75
        response = submitted
        while time.monotonic() < deadline:
            try:
                delay = max(1, min(10, float(response.headers.get("Retry-After", 2))))
            except ValueError:
                delay = 2
            time.sleep(delay)
            response = _checked(client.get(operation, headers=headers))
            if response.status_code != 200:
                raise DocumentError("Azure returned an invalid analysis result.", 502)
            result = response.json()
            status = result.get("status")
            if status == "succeeded":
                analysis = result["analyzeResult"]
                pages = [
                    {"page": p["pageNumber"], "text": "\n".join(line["content"] for line in p.get("lines", []))}
                    for p in analysis["pages"]
                ]
                if sorted(p["page"] for p in pages) != list(range(1, count + 1)):
                    raise DocumentError("Azure returned an incomplete page set. No partial result was used.", 502)
                tables = [
                    {
                        "pages": sorted({region["pageNumber"] for region in table.get("boundingRegions", [])}),
                        "cells": [
                            {"row": cell["rowIndex"], "column": cell["columnIndex"], "text": cell["content"]}
                            for cell in table.get("cells", [])
                        ],
                    }
                    for table in analysis.get("tables", [])
                ]
                return pages, tables
            if status in ("failed", "canceled"):
                raise DocumentError("Azure could not extract this PDF.", 502)
            if status not in ("notStarted", "running"):
                raise DocumentError("Azure returned an unknown analysis status.", 502)
        raise DocumentError("Azure analysis timed out. Check usage before submitting the document again.", 504)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise DocumentError("Azure Document Intelligence is unavailable or returned an invalid result.", 502) from None


def extract_document(data, mode):
    if not data or len(data) > MAX_BYTES:
        raise DocumentError("Choose a PDF smaller than or equal to 4 MB.", 413)
    reader, count = _read_pdf(data)
    if mode == "azure":
        if count > AZURE_MAX_PAGES:
            raise DocumentError("The Azure F0 pilot accepts at most two pages. Use local extraction for longer PDFs.")
        pages, tables = azure_extract(data, count)
    else:
        try:
            pages = [
                {"page": i, "text": page.extract_text() or ""}
                for i, page in enumerate(reader.pages, 1)
            ]
        except Exception:
            raise DocumentError("Local extraction failed on this PDF.") from None
        tables = []
    return {
        "mode": mode,
        "page_count": count,
        "pages": pages,
        "tables": tables,
        "empty_pages": [p["page"] for p in pages if not p["text"].strip()],
    }


@router.get("/documents", include_in_schema=False)
def documents_page():
    return FileResponse(Path(__file__).with_name("documents.html"))


@router.post("/documents/extract")
async def documents_extract(request: Request, mode: Literal["local", "azure"] = "local"):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/pdf":
        raise HTTPException(415, "Send a PDF with Content-Type application/pdf.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "The PDF exceeds 4 MB.")
        data.extend(chunk)
    try:
        result = await run_in_threadpool(extract_document, bytes(data), mode)
    except DocumentError as error:
        raise HTTPException(error.status, str(error)) from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
