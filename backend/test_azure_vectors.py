import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from llama_index.core.vector_stores import MetadataFilter, MetadataFilters

from backend.azure_vectors import (
    AzureVectorError, CloudVectorIndex, PILOT_RECEIPT, RECEIPT, hydrate, names,
    publish, quota_check, schema, vector_rows, verify_schema,
)


class VectorTests(TestCase):
    def test_schema_and_storage_guard(self):
        s = schema("argulex-test")
        self.assertEqual(s["fields"][2]["type"], "Collection(Edm.Half)")
        self.assertFalse(s["fields"][2]["stored"])
        self.assertEqual(s["vectorSearch"]["algorithms"][0]["kind"], "exhaustiveKnn")
        verify_schema(s, "argulex-test")
        s["fields"][2]["dimensions"] = 256
        with self.assertRaisesRegex(ValueError, "incompatible"):
            verify_schema(s, "argulex-test")
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            quota_check({"storageSize": {"usage": 48_000_000, "quota": 50_000_000},
                         "indexesCount": {"usage": 1, "quota": 3}}, 2_000_000)

    def test_query_and_hydration_preserve_ranking(self):
        keys = [x.encode().hex() for x in ("42:1", "42:0")]
        def handler(request):
            payload = json.loads(request.content)
            if "vec" in request.url.path:
                self.assertEqual(payload["filter"], "case_id eq '42'")
                self.assertTrue(payload["vectorQueries"][0]["exhaustive"])
                return httpx.Response(200, json={"value": [
                    {"id": key, "case_id": "42", "@search.score": 1-i/10}
                    for i,key in enumerate(keys)]})
            self.assertIn("search.in(id", payload["filter"])
            return httpx.Response(200, json={"value": [
                {"id": key, "case_id": "42", "passage": "Evidence", "page": "1"}
                for key in reversed(keys)]})
        with httpx.Client(base_url="https://example.search.windows.net",
                          transport=httpx.MockTransport(handler)) as c:
            rows = vector_rows(c, "vec", [1.0]*512, 2, "42")
            result = hydrate(c, "keyword", rows)
        self.assertEqual([n.node.node_id for n in result], ["42:1", "42:0"])

    def test_cloud_retriever_passes_filter(self):
        index = CloudVectorIndex("keyword", "vector", Mock())
        index.embedder.get_query_embedding.return_value = [1.0]*512
        with patch("backend.azure_vectors.search_client") as client, patch(
            "backend.azure_vectors.vector_rows", return_value=[]
        ) as query:
            index.as_retriever(5, MetadataFilters(filters=[
                MetadataFilter(key="case_folder", value="42")
            ])).retrieve("Question")
            self.assertEqual(query.call_args.args[-1], "42")

    def test_pilot_and_full_publish_reuse_vectors(self):
        manifest = {"embedding_model": "azure-openai/text-embedding-3-small", "embedding_dimensions":512,
                    "index_backend":"chroma", "passage_digest":"a"*64, "passage_count":3,
                    "keyword_release":"source"}
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)/"release"/"index"
            directory.mkdir(parents=True)
            keyword, vector = names(directory, manifest)
            state = {"schema":None, "docs":{}}
            ids = [f"42:{i}" for i in range(3)]
            collection = Mock()
            def get(limit, offset, include):
                batch = ids[offset:offset+limit]
                return {"ids":batch, "embeddings":[[1.0]*512 for _ in batch],
                        "metadatas":[{"case_folder":"42"} for _ in batch]}
            collection.get.side_effect = get
            def handler(request):
                path = request.url.path
                data = json.loads(request.content) if request.content else {}
                if path == "/servicestats":
                    return httpx.Response(200, json={"counters":{
                        "storageSize":{"usage":27_000_000 + 1200*len(state["docs"]),"quota":50_000_000},
                        "indexesCount":{"usage":1+bool(state["schema"]),"quota":3}}})
                if keyword in path:
                    if path.endswith("/search.stats"):
                        return httpx.Response(200, json={"documentCount":3, "storageSize":27_000_000})
                    if path.endswith("/docs/search.post.search"):
                        return httpx.Response(200, json={"value":[
                            {"id": key, "case_id":"42", "passage":"Evidence"}
                            for key in state["docs"] if key in data["filter"]]})
                    return httpx.Response(200, json={"fields":[{"name":"id","filterable":True}]})
                if vector in path:
                    if path.endswith("/search.stats"):
                        return httpx.Response(200, json={"documentCount":len(state["docs"]),
                                                       "storageSize":1200*len(state["docs"])})
                    if path.endswith("/docs/$count"):
                        return httpx.Response(200,text=str(len(state["docs"])))
                    if path.endswith("/docs/search.index"):
                        for doc in data["value"]:
                            state["docs"][doc["id"]] = doc
                        return httpx.Response(200,json={"value":[
                            {"key":d["id"],"status":True} for d in data["value"]]})
                    if path.endswith("/docs/search.post.search"):
                        keys = sorted(state["docs"])
                        if "skip" in data:
                            keys = keys[data["skip"]:data["skip"]+data["top"]]
                        return httpx.Response(200,json={"value":[
                            {"id":key,"case_id":"42","@search.score":1} for key in keys]})
                    if request.method == "PUT":
                        state["schema"] = data
                        return httpx.Response(201,json=data)
                    return httpx.Response(200,json=state["schema"]) if state["schema"] else httpx.Response(404)
                raise AssertionError(path)
            with httpx.Client(base_url="https://example.search.windows.net",
                              transport=httpx.MockTransport(handler)) as client, patch(
                "backend.azure_vectors.PILOT_COUNT", 2
            ), patch("backend.azure_vectors.BATCH_SIZE",2):
                publish(client, client, directory, manifest, collection)
                self.assertTrue((directory/PILOT_RECEIPT).is_file())
                self.assertFalse((directory/RECEIPT).exists())
                publish(client, client, directory, manifest, collection, full=True)
                self.assertEqual(len(state["docs"]),3)
                self.assertTrue((directory/RECEIPT).is_file())
