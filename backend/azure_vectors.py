"""Publish a capacity-tested Azure vector-only index and hydrate results from the keyword index."""
import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv
from llama_index.core.schema import NodeWithScore, TextNode

from backend.azure_search import FIELDS, index_name, search_client, upload_batch
from backend.corpus_config import BACKEND_DIR, corpus_config, keyword_release
from backend.embeddings import AZURE_MODEL, load_embedder

PILOT_COUNT = 1024
BATCH_SIZE = 64
MARGIN = 1_000_000
RECEIPT = "azure-vector-ready.json"
PILOT_RECEIPT = "azure-vector-pilot.json"


class AzureVectorError(RuntimeError):
    """Sanitized cloud retrieval or configuration failure."""


def names(directory, manifest):
    if (
        manifest.get("embedding_model") != AZURE_MODEL
        or manifest.get("embedding_dimensions") != 512
        or manifest.get("index_backend") != "chroma"
        or not re.fullmatch(r"[a-f0-9]{64}", manifest.get("passage_digest", ""))
    ):
        raise ValueError("Use the verified 512-dimensional Azure embedding release.")
    return (index_name(keyword_release(directory, manifest)),
            index_name(f"{directory.parent.name}-vec-{manifest['passage_digest'][:8]}"))


def schema(name):
    return {
        "name": name,
        "fields": [
            {"name": "id", "type": "Edm.String", "key": True, "searchable": False,
             "filterable": True, "sortable": True, "facetable": False, "retrievable": True},
            {"name": "case_id", "type": "Edm.String", "filterable": True, "searchable": False,
             "sortable": False, "facetable": False, "retrievable": True},
            {"name": "embedding", "type": "Collection(Edm.Half)", "dimensions": 512,
             "searchable": True, "retrievable": False, "stored": False,
             "filterable": False, "sortable": False, "facetable": False,
             "vectorSearchProfile": "exact-cosine"},
        ],
        "vectorSearch": {
            "algorithms": [{"name": "exact", "kind": "exhaustiveKnn",
                            "exhaustiveKnnParameters": {"metric": "cosine"}}],
            "profiles": [{"name": "exact-cosine", "algorithm": "exact"}],
        },
    }


def verify_schema(actual, name):
    expected = schema(name)
    fields = {f["name"]: f for f in actual["fields"]}
    if set(fields) != {f["name"] for f in expected["fields"]}:
        raise ValueError("Existing vector index has a different schema. Refusing to change it.")
    for field in expected["fields"]:
        if any(fields[field["name"]].get(k) != v for k, v in field.items()):
            raise ValueError("Existing vector index has incompatible field settings.")
    v = actual.get("vectorSearch", {})
    if not any(a.get("name") == "exact" and a.get("kind") == "exhaustiveKnn"
               and a.get("exhaustiveKnnParameters", {}).get("metric") == "cosine"
               for a in v.get("algorithms", [])):
        raise ValueError("Existing vector index uses a different similarity algorithm.")
    if not any(p.get("name") == "exact-cosine" and p.get("algorithm") == "exact"
               for p in v.get("profiles", [])):
        raise ValueError("Existing vector index uses a different profile.")


def request_json(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def stats(client, name=None):
    if name:
        return request_json(client, "GET", f"/indexes('{name}')/search.stats")
    return request_json(client, "GET", "/servicestats")["counters"]


def quota_check(counters, additional, *, new=False):
    storage, indexes = counters["storageSize"], counters["indexesCount"]
    room = storage["quota"] - storage["usage"]
    if new and indexes["usage"] >= indexes["quota"]:
        raise ValueError("No Azure Search index slot is available.")
    if room < additional + MARGIN:
        raise ValueError(f"Insufficient free storage: {room/1e6:.2f} MB remains; estimated next usage "
                         f"{additional/1e6:.2f} MB plus 1 MB reserve. No tier upgrade attempted.")


def vector_rows(client, vector_name, vector, limit, case_id=None):
    if len(vector) != 512 or not all(math.isfinite(x) for x in vector):
        raise ValueError("Expected a finite 512-dimensional query vector.")
    body = {
        "vectorQueries": [{"kind": "vector", "vector": list(map(float, vector)),
                           "fields": "embedding", "k": limit, "exhaustive": True}],
        "top": limit, "select": "id,case_id", "vectorFilterMode": "preFilter",
    }
    if case_id is not None:
        body["filter"] = "case_id eq '" + case_id.replace("'", "''") + "'"
    return request_json(client, "POST", f"/indexes('{vector_name}')/docs/search.post.search",
                        json=body)["value"]


def hydrate(client, keyword_name, rows):
    if not rows:
        return []
    keys = [row["id"] for row in rows]
    if len(set(keys)) != len(keys) or any(not re.fullmatch(r"[0-9a-f]+", key) for key in keys):
        raise ValueError("Azure vector index returned invalid passage IDs.")
    body = {"search": "*", "top": len(keys), "select": ",".join(FIELDS),
            "filter": "search.in(id, '" + ",".join(keys) + "', ',')"}
    documents = request_json(client, "POST", f"/indexes('{keyword_name}')/docs/search.post.search",
                             json=body)["value"]
    by_id = {d["id"]: d for d in documents}
    if set(by_id) != set(keys):
        raise ValueError("Some vector results have no corresponding keyword passage.")
    result = []
    for row in rows:
        doc = by_id[row["id"]]
        if doc["case_id"] != row["case_id"]:
            raise ValueError("Vector and keyword indexes disagree on case ID.")
        result.append(NodeWithScore(
            node=TextNode(id_=bytes.fromhex(doc["id"]).decode(), text=doc["passage"],
                          metadata={"case_folder": doc["case_id"], "page": doc.get("page")}),
            score=row.get("@search.score"),
        ))
    return result


class CloudVectorIndex:
    """Minimal retriever interface used by the existing legal evidence reranker."""
    def __init__(self, keyword_name, vector_name, embedder):
        self.keyword_name, self.vector_name, self.embedder = keyword_name, vector_name, embedder

    def as_retriever(self, similarity_top_k, filters=None):
        case_id = None
        if filters:
            items = filters.filters
            if len(items) != 1 or items[0].key != "case_folder" or items[0].operator.value != "==":
                raise ValueError("Cloud vector retrieval supports the named-case equality filter only.")
            case_id = str(items[0].value)
        return CloudRetriever(self, similarity_top_k, case_id)


class CloudRetriever:
    def __init__(self, index, limit, case_id):
        self.index, self.limit, self.case_id = index, limit, case_id

    def retrieve(self, prompt):
        vector = self.index.embedder.get_query_embedding(prompt)
        try:
            with search_client("AZURE_SEARCH_QUERY_KEY") as client:
                rows = vector_rows(client, self.index.vector_name, vector, self.limit, self.case_id)
                return hydrate(client, self.index.keyword_name, rows)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise AzureVectorError("Azure vector retrieval unavailable or indexes are inconsistent.") from None


def binding(directory, manifest, host):
    keyword, vector = names(directory, manifest)
    return {"vector_index": vector, "keyword_index": keyword, "search_host": host,
            "passage_digest": manifest["passage_digest"], "dimensions": 512,
            "passage_count": manifest["passage_count"]}


def verified_binding(directory, manifest):
    with search_client("AZURE_SEARCH_QUERY_KEY") as client:
        expected = binding(directory, manifest, client.base_url.host)
    try:
        actual = json.loads((directory / RECEIPT).read_text())
    except (OSError, ValueError):
        raise AzureVectorError("Publish and verify the full Azure vector index first.") from None
    if actual != expected:
        raise AzureVectorError("Azure vector index receipt does not match the active corpus or service.")
    return actual


def cloud_index(directory, manifest):
    try:
        receipt = verified_binding(directory, manifest)
    except ValueError:
        raise AzureVectorError("Azure vector release configuration is invalid.") from None
    return CloudVectorIndex(receipt["keyword_index"], receipt["vector_index"],
                            load_embedder(AZURE_MODEL, manifest=manifest))


def batches(collection, count):
    for offset in range(0, count, BATCH_SIZE):
        batch = collection.get(limit=min(BATCH_SIZE, count-offset), offset=offset,
                               include=["embeddings", "metadatas"])
        rows = []
        for key, vector, meta in zip(batch["ids"], batch["embeddings"], batch["metadatas"], strict=True):
            values = list(map(float, vector))
            if len(values) != 512 or not all(math.isfinite(x) for x in values) or not any(values):
                raise ValueError("Invalid local embedding found. No index activation.")
            rows.append({"@search.action": "upload", "id": key.encode().hex(),
                         "case_id": meta["case_folder"], "embedding": values})
        if not rows:
            raise ValueError("Local collection returned no vectors before expected count.")
        yield rows


def verify_ids(client, name, expected):
    actual = {}
    for offset in range(0, len(expected), 1000):
        body = {"search": "*", "select": "id,case_id", "orderby": "id asc",
                "top": min(1000, len(expected)-offset), "skip": offset}
        rows = request_json(client, "POST", f"/indexes('{name}')/docs/search.post.search", json=body)["value"]
        for row in rows:
            actual[row["id"]] = row["case_id"]
    if actual != expected:
        raise ValueError("Vector index IDs or case metadata differ from the source. Rerun with --replay.")


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def publish(writer, reader, directory, manifest, collection, *, full=False, replay=False):
    record = binding(directory, manifest, writer.base_url.host)
    keyword, name = record["keyword_index"], record["vector_index"]
    total = manifest["passage_count"]
    requested = total if full else min(PILOT_COUNT, total)
    path = f"/indexes('{name}')"
    keyword_schema = request_json(writer, "GET", f"/indexes('{keyword}')")
    if not any(f.get("name") == "id" and f.get("filterable") for f in keyword_schema["fields"]):
        raise ValueError("Keyword passage ID must be filterable for the cross-index join.")
    if stats(writer, keyword)["documentCount"] != total:
        raise ValueError("Existing keyword index count differs from the release.")

    response = writer.get(path)
    new = response.status_code == 404
    existing = {"storageSize": 0, "documentCount": 0}
    if not new:
        response.raise_for_status()
        verify_schema(response.json(), name)
        existing = stats(writer, name)
    if not full and existing["documentCount"] > requested:
        raise ValueError("This index already exceeds pilot size. Resume full publication instead.")
    if full:
        try:
            pilot = json.loads((directory / PILOT_RECEIPT).read_text())
        except (OSError, ValueError):
            raise ValueError("Run --pilot and measure storage before full publication.") from None
        if pilot.get("binding") != record or pilot.get("count") != min(PILOT_COUNT, total):
            raise ValueError("Pilot receipt does not match the current release and service.")
        projected = math.ceil(max(total * 1024, pilot["bytes"] * total / pilot["count"]) * 1.10)
    else:
        projected = requested * (1024 + 256)
    quota_check(stats(writer), max(0, projected - existing["storageSize"]), new=new)
    if new:
        response = writer.put(path, headers={"If-None-Match": "*"}, json=schema(name))
        response.raise_for_status()
    checkpoint = directory / f".azure-vector-{writer.base_url.host}-{name}.log"
    if new or replay:
        checkpoint.unlink(missing_ok=True)
    completed = set(checkpoint.read_text().splitlines()) if checkpoint.exists() else set()
    expected, first = {}, None
    done = 0
    for rows in batches(collection, requested):
        first = first or rows[0]
        expected.update((r["id"], r["case_id"]) for r in rows)
        signature = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        if signature not in completed:
            upload_batch(writer, f"{path}/docs/search.index", rows)
            with checkpoint.open("a") as file:
                file.write(signature + "\n")
        done += len(rows)
        if done % 1024 == 0 or done == requested:
            quota_check(stats(writer), 0)
            print(f"Confirmed {done:,}/{requested:,} vectors", flush=True)
    if len(expected) != requested:
        raise ValueError("Local vector count or IDs do not match the expected batch.")
    for _ in range(15):
        measured = stats(writer, name)
        count_response = reader.get(f"{path}/docs/$count")
        count_response.raise_for_status()
        if int(count_response.text) == requested and measured["documentCount"] == requested and measured["storageSize"] > 0:
            break
        time.sleep(4)
    else:
        raise ValueError("Azure statistics have not settled. Rerun the same command in a few minutes.")
    verify_ids(reader, name, expected)
    hits = vector_rows(reader, name, first["embedding"], 5, first["case_id"])
    hydrated = hydrate(reader, keyword, hits)
    if not hydrated or not any(n.metadata["case_folder"] == first["case_id"] for n in hydrated):
        raise ValueError("Named-case vector query and keyword hydration failed.")
    if full:
        write_json(directory / RECEIPT, record)
        print(f"Verified full Azure vector index {name}: {requested:,} passages.")
    else:
        write_json(directory / PILOT_RECEIPT, {"binding": record, "count": requested,
                                              "bytes": measured["storageSize"]})
        print(f"Verified pilot: {requested:,} passages; measured {measured['storageSize']/1e6:.2f} MB. "
              f"Projected full vector index {measured['storageSize']*total/requested/1e6:.2f} MB before reserve.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release", required=True, type=Path)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--pilot", action="store_true")
    mode.add_argument("--publish", action="store_true", help="Expand verified pilot to the full corpus")
    p.add_argument("--replay", action="store_true", help="Replay uploaded batches if a checkpoint is stale")
    args = p.parse_args()
    if args.replay and not (args.pilot or args.publish):
        p.error("--replay requires --pilot or --publish")
    load_dotenv(BACKEND_DIR / ".env")
    os.environ["ARGULEX_CORPUS_RELEASE"] = str(args.release)
    try:
        _, directory, manifest = corpus_config()
        keyword, vector = names(directory, manifest)
        print(f"Keyword index: {keyword}; vector index: {vector}. "
              f"Raw half-precision storage: {manifest['passage_count'] * 1024/1e6:.2f} MB.")
        if not args.pilot and not args.publish:
            print("Plan only: no writes or Azure embedding requests.")
            return
        from backend.migrate_embeddings import inspect_collection, open_collection
        with (directory / ".azure-vectors.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            collection = open_collection(directory)
            local, _, _ = inspect_collection(collection)
            if any(local[k] != manifest[k] for k in ("case_count", "passage_count", "passage_digest")):
                raise ValueError("Local index differs from release manifest.")
            with search_client("AZURE_SEARCH_ADMIN_KEY") as writer, search_client("AZURE_SEARCH_QUERY_KEY") as reader:
                publish(writer, reader, directory, manifest, collection, full=args.publish, replay=args.replay)
    except httpx.HTTPStatusError as error:
        p.exit(1, f"Azure Search returned HTTP {error.response.status_code}. Existing keyword index unchanged.\n")
    except (OSError, ValueError, KeyError, httpx.RequestError) as error:
        p.exit(1, f"Vector publish stopped: {error}\n")


if __name__ == "__main__":
    main()
