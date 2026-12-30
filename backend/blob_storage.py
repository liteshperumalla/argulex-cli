"""Opt-in, localhost-only pilot archive for public or synthetic PDFs."""
import os
import re
from contextlib import contextmanager, closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from dotenv import dotenv_values
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from backend.document_intelligence import MAX_BYTES, DocumentError, _read_pdf

router = APIRouter()
PREFIX = "pilot/"


def _configuration():
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    def setting(name):
        return os.environ.get(name, config.get(name) or "").strip()
    url = setting("AZURE_STORAGE_ACCOUNT_URL").rstrip("/")
    container = setting("AZURE_STORAGE_CONTAINER")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise HTTPException(503, "Configure a valid Azure Blob storage account URL.") from None
    if (
        parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", parsed.hostname or "")
        or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment
        or container != "argulex-public-pilot"
    ):
        raise HTTPException(503, "Configure the storage account HTTPS URL and private argulex-public-pilot container.")
    return url, container


@contextmanager
def _container():
    url, name = _configuration()
    try:
        from azure.identity import AzureCliCredential
        from azure.storage.blob import BlobServiceClient
        from azure.core.exceptions import AzureError, ResourceNotFoundError
    except ImportError:
        raise HTTPException(503, "Install azure-identity and azure-storage-blob for the pilot archive.") from None

    try:
        with closing(AzureCliCredential(process_timeout=10)) as credential, BlobServiceClient(
            account_url=url, credential=credential, retry_total=0,
            connection_timeout=5, read_timeout=15, logging_enable=False,
        ) as service:
            yield service.get_container_client(name)
    except ResourceNotFoundError:
        raise HTTPException(404, "Archive container or document not found.") from None
    except AzureError as error:
        if getattr(error, "status_code", None) in (401, 403):
            raise HTTPException(503, "Archive access denied. Check Azure CLI sign-in and Storage Blob Data Contributor.") from None
        if getattr(error, "status_code", None) == 429:
            raise HTTPException(429, "Azure Storage is rate limited. Try again later.") from None
        raise HTTPException(502, "Azure Storage could not complete the operation.") from None


def _require_local(request):
    # A future hosted deployment needs application authentication/authorization;
    # do not expose this local single-user archive through a public reverse proxy.
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "The document archive is limited to local development.")


def _blob_name(document_id):
    return PREFIX + document_id.hex + ".pdf"


def _content_settings(document_id):
    from azure.storage.blob import ContentSettings
    return ContentSettings(content_type="application/pdf",
                           content_disposition=f'attachment; filename="argulex-{document_id.hex}.pdf"')


def save_pdf(data):
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(413, "Choose a PDF of 4 MB or less.")
    try:
        _, count = _read_pdf(data)
    except DocumentError as error:
        raise HTTPException(error.status, str(error)) from None
    document_id = uuid4()
    with _container() as container:
        container.get_blob_client(_blob_name(document_id)).upload_blob(
            data, overwrite=False, content_settings=_content_settings(document_id),
            metadata={"page_count": str(count)}, max_concurrency=1,
        )
    return {"document_id": str(document_id), "page_count": count, "bytes": len(data)}


def retrieve_pdf(document_id):
    with _container() as container:
        blob = container.get_blob_client(_blob_name(document_id))
        properties = blob.get_blob_properties()
        if not 0 < properties.size <= MAX_BYTES:
            raise HTTPException(413, "The archived file is outside the pilot size limit.")
        data = blob.download_blob(offset=0, length=properties.size, max_concurrency=1).readall()
    if not data.startswith(b"%PDF-") or len(data) > MAX_BYTES:
        raise HTTPException(502, "The archived PDF is invalid.")
    return data


def delete_pdf(document_id):
    with _container() as container:
        container.get_blob_client(_blob_name(document_id)).delete_blob()


@router.post("/documents/archive")
async def archive_pdf(request: Request, consent: bool = False):
    _require_local(request)
    if not consent:
        raise HTTPException(422, "Explicitly authorize storing this public or synthetic PDF in Azure.")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/pdf":
        raise HTTPException(415, "Send a PDF with Content-Type application/pdf.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "The PDF exceeds 4 MB.")
        data.extend(chunk)
    result = await run_in_threadpool(save_pdf, bytes(data))
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/documents/archive/{document_id}")
def download_archive(request: Request, document_id: UUID):
    _require_local(request)
    return Response(
        retrieve_pdf(document_id), media_type="application/pdf",
        headers={"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff",
                 "Content-Disposition":f'attachment; filename="argulex-{document_id.hex}.pdf"'},
    )


@router.delete("/documents/archive/{document_id}")
def remove_archive(request: Request, document_id: UUID, confirm: bool = False):
    _require_local(request)
    if not confirm:
        raise HTTPException(422, "Explicit confirmation is required to delete the archived file.")
    delete_pdf(document_id)
    return Response(status_code=204, headers={"Cache-Control":"no-store"})


if __name__ == "__main__":
    try:
        with _container() as container:
            properties = container.get_container_properties()
            if properties.get("public_access"):
                raise HTTPException(503, "The pilot container must be private.")
    except HTTPException as error:
        raise SystemExit(error.detail) from None
    print("Azure Blob Storage verification: private pilot container accessible. No files uploaded.")
