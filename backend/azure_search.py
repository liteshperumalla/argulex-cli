"""Publish public opinion passages and retrieve keyword matches from Azure AI Search."""
import argparse
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from llama_index.core.schema import NodeWithScore, TextNode

from backend.corpus_config import BACKEND_DIR, corpus_config

API_VERSION = "2025-09-01"
BATCH_SIZE = 64
UPLOAD_TIMEOUT = 45
UPLOAD_ATTEMPTS = 7
RETRYABLE_UPLOAD_STATUS = {409, 422, 503}
FIELDS = ("id", "case_id", "page", "title", "passage")


@contextmanager
def search_client(key_name):
    endpoint = urlsplit(os.getenv("AZURE_SEARCH_ENDPOINT", "").strip())
    key = os.getenv(key_name, "").strip()
    if (
        not re.fullmatch(r"[a-z0-9-]+\.search\.windows\.net", endpoint.netloc)
        or endpoint.scheme != "https"
        or endpoint.path not in ("", "/")
        or endpoint.query or endpoint.fragment or not key
    ):
        raise ValueError(f"Set a valid AZURE_SEARCH_ENDPOINT and {key_name}.")
    with httpx.Client(
        base_url=f"https://{endpoint.netloc}", headers={"api-key": key},
        params={"api-version": API_VERSION}, timeout=10, follow_redirects=False,
    ) as client:
        yield client


def index_name(release):
    name = f"argulex-{release}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,126}[a-z0-9]", name):
        raise ValueError("Azure Search release names must use lowercase letters, digits and hyphens.")
    return name


class AzureKeywordSearch:
    def __init__(self, name):
        self.name = name

    def retrieve(self, prompt, limit, case_id=None):
        with search_client("AZURE_SEARCH_QUERY_KEY") as client:
            return query(client, self.name, prompt, limit, case_id)


def query(client, name, prompt, limit, case_id=None):
    body = {
        "search": prompt or "*", "top": limit, "queryType": "simple",
        "searchFields": "title,passage", "select": ",".join(FIELDS),
    }
    if case_id is not None:
        escaped = case_id.replace("'", "''")
        body["filter"] = f"case_id eq '{escaped}'"
    response = client.post(f"/indexes('{name}')/docs/search.post.search", json=body)
    response.raise_for_status()
    return [
        NodeWithScore(node=TextNode(
            id_=bytes.fromhex(doc["id"]).decode(),
            text=doc["passage"],
            metadata={"case_folder": doc["case_id"], "page": doc.get("page")},
        ))
        for doc in response.json()["value"]
    ]


def schema(name):
    return {
        "name": name,
        "fields": [
            {"name": "id", "type": "Edm.String", "key": True, "searchable": False},
            {"name": "case_id", "type": "Edm.String", "filterable": True, "searchable": False},
            {"name": "page", "type": "Edm.String", "searchable": False},
            {"name": "title", "type": "Edm.String", "searchable": True},
            {"name": "passage", "type": "Edm.String", "searchable": True},
        ],
    }


def passage_batches(collection, count):
    for offset in range(0, count, BATCH_SIZE):
        batch = collection.get(limit=BATCH_SIZE, offset=offset, include=["documents", "metadatas"])
        documents = []
        for key, text, meta in zip(batch["ids"], batch["documents"], batch["metadatas"], strict=True):
            page = meta.get("page")
            documents.append({
                "@search.action": "mergeOrUpload", "id": key.encode().hex(),
                "case_id": meta["case_folder"], "title": meta.get("case_name", ""),
                "page": str(page) if page is not None else None, "passage": text,
            })
        if documents:
            yield documents


def upload_batch(client, path, documents):
    pending = documents
    for attempt in range(UPLOAD_ATTEMPTS):
        retry_after = ""
        try:
            response = client.post(path, json={"value": pending}, timeout=UPLOAD_TIMEOUT)
        except httpx.TimeoutException:
            if attempt == UPLOAD_ATTEMPTS - 1:
                raise
            reason = "timed out"
        else:
            retry_after = response.headers.get("Retry-After", "")
            reason = "returned HTTP 503"
            if response.status_code != 503:
                response.raise_for_status()
                results = response.json()["value"]
                statuses = {row.get("key"): row for row in results}
                if len(results) != len(pending) or set(statuses) != {doc["id"] for doc in pending}:
                    raise ValueError("Azure returned an unexpected set of document results.")
                pending = [doc for doc in pending if not statuses[doc["id"]]["status"]]
                if not pending:
                    return
                codes = {statuses[doc["id"]].get("statusCode") for doc in pending}
                if not codes <= RETRYABLE_UPLOAD_STATUS:
                    raise ValueError(f"Azure rejected part of the batch (document statuses: {codes}).")
                reason = f"reported retryable document statuses {sorted(codes)}"
            if attempt == UPLOAD_ATTEMPTS - 1:
                response.raise_for_status()
                raise ValueError("Azure kept rejecting part of the batch after retries.")
        delay = 2 ** attempt
        if re.fullmatch(r"[0-9]{1,6}", retry_after):
            delay = min(60, max(delay, int(retry_after)))
        print(f"Azure Search {reason}. Retrying {len(pending)} passages in {delay}s.", flush=True)
        time.sleep(delay)


def publish(client, name, collection, count, *, checkpoint=None):
    path = f"/indexes('{name}')"
    # Reusing deterministic document keys makes interrupted uploads safe to rerun.
    result = client.put(path, headers={"If-None-Match": "*"}, json=schema(name))
    if result.status_code != 412:
        result.raise_for_status()
        if checkpoint is not None:
            checkpoint.unlink(missing_ok=True)
    completed = set()
    if checkpoint is not None and checkpoint.is_file():
        completed = set(checkpoint.read_text(encoding="ascii").splitlines())
    uploaded = skipped = 0
    first_case = None
    for documents in passage_batches(collection, count):
        first_case = first_case or documents[0]["case_id"]
        signature = hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()
        if signature in completed:
            skipped += len(documents)
        else:
            upload_batch(client, f"{path}/docs/search.index", documents)
            if checkpoint is not None:
                with checkpoint.open("a", encoding="ascii") as progress:
                    progress.write(signature + "\n")
        uploaded += len(documents)
        if uploaded % 2048 == 0:
            print(f"Confirmed {uploaded:,} passages ({skipped:,} from checkpoint)", flush=True)
    if first_case is None or uploaded != count:
        raise ValueError("The local index did not supply the expected passage count.")

    for _ in range(12):
        response = client.get(f"{path}/docs/$count")
        response.raise_for_status()
        if int(response.text) == count and query(client, name, "", 1, first_case):
            return
        time.sleep(2)
    raise ValueError("Azure has not verified the passage count and case filter. Check the index before enabling it.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="Upload to the configured search service")
    parser.add_argument("--replay", action="store_true", help="Replay all batches and replace the local checkpoint")
    args = parser.parse_args()
    if args.replay and not args.publish:
        parser.error("--replay requires --publish.")
    load_dotenv(BACKEND_DIR / ".env")
    os.environ["ARGULEX_CORPUS_RELEASE"] = str(args.release)
    _, directory, manifest = corpus_config()
    name = index_name(directory.parent.name)
    if manifest.get("index_backend") != "chroma":
        parser.error("Use a verified Chroma corpus release.")
    count = manifest["passage_count"]
    print(f"{name}: {manifest['case_count']:,} opinions, {count:,} passages", flush=True)
    if not args.publish:
        return

    from chromadb import PersistentClient
    from chromadb.config import Settings
    from backend.expand_corpus import COLLECTION

    collection = PersistentClient(
        path=str(directory / "chroma"), settings=Settings(anonymized_telemetry=False)
    ).get_collection(COLLECTION)
    if collection.count() != count:
        parser.error("Local passage count differs from the manifest.")
    try:
        with search_client("AZURE_SEARCH_QUERY_KEY") as reader:
            with search_client("AZURE_SEARCH_ADMIN_KEY") as writer:
                checkpoint = directory / f".azure-search-{writer.base_url.host}.log"
                if args.replay:
                    checkpoint.unlink(missing_ok=True)
                publish(writer, name, collection, count, checkpoint=checkpoint)
            if not query(reader, name, "", 1):
                raise ValueError("The Azure query key did not return an indexed passage.")
    except httpx.HTTPStatusError as error:
        parser.error(f"Azure Search returned HTTP {error.response.status_code}.")
    except (httpx.RequestError, ValueError) as error:
        parser.error(str(error))
    print(f"Verified {name} with the Azure query key.")


if __name__ == "__main__":
    main()
