"""Opt-in, authenticated saved public/synthetic research snapshots in Cosmos DB."""
import argparse
import json
import os
import re
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from dotenv import dotenv_values
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from backend.entra_auth import hosted_mode

router = APIRouter(prefix="/workspaces")
DATABASE = "argulex"
CONTAINER = "research"
MAX_BODY = 256 * 1024
RETENTION_SECONDS = 90 * 24 * 60 * 60


def endpoint():
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    enabled = os.environ.get("ARGULEX_COSMOS_ENABLED", config.get("ARGULEX_COSMOS_ENABLED") or "").strip()
    if enabled != "true":
        return None
    value = os.environ.get("AZURE_COSMOS_ENDPOINT", config.get("AZURE_COSMOS_ENDPOINT") or "").strip().rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9][a-z0-9-]{1,42}[a-z0-9]\.documents\.azure\.com(?::443)?", value):
        raise HTTPException(503, "Configure the Cosmos DB account HTTPS endpoint.")
    return value


def owner_for(request):
    # EntraAuth authorizes exactly one tenant/object ID in this pilot.
    # Never trust an owner or partition key supplied by a browser.
    auth = getattr(request.app.state, "entra_auth", None)
    if auth is None or not auth.signed_in(request):
        raise HTTPException(401, "Sign in to save or access research.")
    return f"{auth.config.tenant}:{auth.config.allowed_user}"


class Evidence(BaseModel):
    model_config = ConfigDict(extra="ignore")
    number: int = Field(ge=1, le=5)
    case_id: str | int | None = None
    case_name: str | None = Field(None, max_length=500)
    court: str | None = Field(None, max_length=300)
    date_filed: str | None = Field(None, max_length=40)
    citations: list[str] = Field(default_factory=list, max_length=30)
    url: str | None = Field(None, max_length=1000)
    passage: str = Field(min_length=1, max_length=20000)
    page: int | str | None = None


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=4000)
    answer: str = Field(min_length=1, max_length=40000)
    provider: str = Field(default="", max_length=40)
    sources: list[Evidence] = Field(max_length=5)
    retrieval: str = Field(default="", max_length=150)
    notes: str = Field(default="", max_length=4000)
    consent: bool


@contextmanager
def container():
    url = endpoint()
    if not url:
        raise HTTPException(503, "Saved research is not enabled.")
    try:
        from azure.cosmos import CosmosClient, exceptions
        from azure.core.exceptions import AzureError
        from azure.identity import AzureCliCredential, ManagedIdentityCredential
    except ImportError:
        raise HTTPException(503, "Install azure-cosmos and azure-identity.") from None
    try:
        credential = ManagedIdentityCredential() if hosted_mode() else AzureCliCredential(process_timeout=10)
        with closing(credential), CosmosClient(
            url, credential=credential, connection_timeout=5, read_timeout=10,
            retry_total=1, logging_enable=False,
        ) as client:
            yield client.get_database_client(DATABASE).get_container_client(CONTAINER)
    except exceptions.CosmosResourceNotFoundError:
        raise HTTPException(404, "Saved research or workspace container not found.") from None
    except AzureError as error:
        status = getattr(error, "status_code", None)
        if status in (401, 403):
            raise HTTPException(503, "Cosmos DB access denied. Check data-plane role assignment.") from None
        if status == 429:
            raise HTTPException(429, "Workspace is busy. Try again later.") from None
        raise HTTPException(502, "Cosmos DB could not complete the operation.") from None


def public_item(item):
    return {key: item[key] for key in ("id", "created_at", "question", "answer", "provider",
                                      "sources", "retrieval", "notes") if key in item}


def save(owner, snapshot):
    if not snapshot.consent:
        raise HTTPException(422, "Confirm that this snapshot contains only public or synthetic material.")
    item = snapshot.model_dump(exclude={"consent"})
    item.update(id=str(uuid4()), owner=owner, created_at=datetime.now(timezone.utc).isoformat(),
                ttl=RETENTION_SECONDS)
    with container() as records:
        records.create_item(body=item)
    return public_item(item)


def list_saved(owner):
    with container() as records:
        return list(records.query_items(
            query="SELECT TOP 50 c.id, c.created_at, c.question, c.provider FROM c WHERE c.owner = @owner ORDER BY c.created_at DESC",
            parameters=[{"name": "@owner", "value": owner}], partition_key=owner, max_item_count=50,
        ))


def retrieve(owner, item_id):
    with container() as records:
        return public_item(records.read_item(item=str(item_id), partition_key=owner))


def remove(owner, item_id):
    with container() as records:
        records.delete_item(item=str(item_id), partition_key=owner)


def response(value, status_code=200):
    return JSONResponse(value, status_code=status_code, headers={"Cache-Control": "no-store"})


@router.get("/status")
def workspace_status(request: Request):
    owner_for(request)
    return response({"enabled": bool(endpoint())})


@router.get("")
def workspace_list(request: Request):
    return response(list_saved(owner_for(request)))


@router.post("")
async def workspace_save(request: Request):
    owner = owner_for(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send application/json.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "Saved research exceeds 256 KB.")
        body.extend(chunk)
    try:
        snapshot = Snapshot.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid saved research fields or size.") from None
    return response(await run_in_threadpool(save, owner, snapshot), 201)


@router.get("/{item_id}")
def workspace_get(request: Request, item_id: UUID):
    return response(retrieve(owner_for(request), item_id))


@router.delete("/{item_id}")
def workspace_delete(request: Request, item_id: UUID):
    remove(owner_for(request), item_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-test", action="store_true", help="Create, read, and delete one synthetic test record")
    args = parser.parse_args()
    try:
        with container() as records:
            properties = records.read()
            if properties.get("partitionKey", {}).get("paths") != ["/owner"] or properties.get("defaultTtl") != RETENTION_SECONDS:
                raise HTTPException(503, "Expected /owner partition key and 90-day TTL.")
        print("Cosmos DB workspace metadata verified; no account keys used.")
        if args.smoke_test:
            owner = "synthetic-test:" + str(uuid4())
            snapshot = Snapshot(question="Synthetic connectivity check", answer="Synthetic test only.",
                                sources=[], consent=True)
            item = save(owner, snapshot)
            try:
                assert retrieve(owner, item["id"])["answer"] == snapshot.answer
                assert any(record["id"] == item["id"] for record in list_saved(owner))
            finally:
                remove(owner, item["id"])
            print("Synthetic write/read/list/delete succeeded; test record removed.")
    except HTTPException as error:
        parser.error(str(error.detail))


if __name__ == "__main__":
    main()
