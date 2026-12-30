import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

from backend.azure_search import index_name, publish, query, upload_batch


class AzureSearchTests(TestCase):
    def test_publish_and_query_keep_local_passage_id(self):
        collection = Mock()
        collection.get.return_value = {
            "ids": ["42:0"], "documents": ["The appeal is dismissed."],
            "metadatas": [{"case_folder": "42", "case_name": "Example", "page": 3}],
        }
        name = index_name("us-appellate-v3")
        uploaded = []
        requests = []

        def service(request):
            requests.append((request.method, request.url.path.split("/")[-1]))
            if request.method == "PUT":
                self.assertEqual(request.headers["If-None-Match"], "*")
                return httpx.Response(412)
            if request.url.path.endswith("/search.index"):
                uploaded.extend(json.loads(request.content)["value"])
                return httpx.Response(200, json={"value": [{"key": uploaded[-1]["id"], "status": True}]})
            if request.url.path.endswith("/$count"):
                return httpx.Response(200, text="1")
            self.assertEqual(json.loads(request.content)["filter"], "case_id eq '42'")
            return httpx.Response(200, json={"value": uploaded})

        with httpx.Client(base_url="https://example.search.windows.net",
                          transport=httpx.MockTransport(service)) as client:
            publish(client, name, collection, 1)
            result, = query(client, name, "appeal dismissed", 1, "42")
        self.assertEqual(result.node.node_id, "42:0")
        self.assertEqual(result.metadata["page"], "3")
        self.assertEqual(result.get_content(), "The appeal is dismissed.")
        self.assertEqual(requests[-1], ("POST", "search.post.search"))

    def test_partial_upload_fails_before_verification(self):
        collection = Mock()
        collection.get.return_value = {
            "ids": ["42:0"], "documents": ["Opinion"],
            "metadatas": [{"case_folder": "42"}],
        }

        def service(request):
            if request.method == "PUT":
                return httpx.Response(201)
            return httpx.Response(207, json={"value": [{"key": "34323a30", "status": False, "statusCode": 400}]})

        with httpx.Client(base_url="https://example.search.windows.net",
                          transport=httpx.MockTransport(service)) as client:
            with self.assertRaisesRegex(ValueError, "rejected part"):
                publish(client, index_name("us-appellate-v3"), collection, 1)


    def test_busy_upload_then_partial_success_retries_only_failed_documents(self):
        submitted = []

        def service(request):
            ids = [doc["id"] for doc in json.loads(request.content)["value"]]
            submitted.append(ids)
            if len(submitted) == 1:
                return httpx.Response(503, headers={"Retry-After": "3"})
            if len(submitted) == 2:
                return httpx.Response(207, json={"value": [
                    {"key": "a", "status": True, "statusCode": 201},
                    {"key": "b", "status": False, "statusCode": 503},
                ]})
            return httpx.Response(200, json={"value": [
                {"key": "b", "status": True, "statusCode": 201},
            ]})

        with (
            httpx.Client(base_url="https://example.search.windows.net",
                         transport=httpx.MockTransport(service)) as client,
            patch("backend.azure_search.time.sleep") as sleep,
        ):
            upload_batch(client, "/docs/search.index", [{"id": "a"}, {"id": "b"}])
        self.assertEqual(submitted, [["a", "b"], ["a", "b"], ["b"]])
        self.assertEqual([call.args for call in sleep.call_args_list], [(3,), (2,)])

    def test_timeout_retries_and_successful_batch_is_checkpointed(self):
        collection = Mock()
        collection.get.return_value = {
            "ids": ["42:0"], "documents": ["Opinion"],
            "metadatas": [{"case_folder": "42"}],
        }
        submissions = []
        published = []

        def service(request):
            if request.method == "PUT":
                return httpx.Response(201 if not published else 412)
            if request.url.path.endswith("/search.index"):
                docs = json.loads(request.content)["value"]
                submissions.append(docs)
                if len(submissions) == 1:
                    raise httpx.ReadTimeout("timed out", request=request)
                published.extend(docs)
                return httpx.Response(200, json={"value": [{"key": docs[0]["id"], "status": True}]})
            if request.url.path.endswith("/$count"):
                return httpx.Response(200, text="1")
            return httpx.Response(200, json={"value": published})

        with (
            httpx.Client(base_url="https://example.search.windows.net",
                         transport=httpx.MockTransport(service)) as client,
            TemporaryDirectory() as temporary,
            patch("backend.azure_search.time.sleep"),
        ):
            checkpoint = Path(temporary) / "upload.log"
            name = index_name("us-appellate-v3")
            publish(client, name, collection, 1, checkpoint=checkpoint)
            publish(client, name, collection, 1, checkpoint=checkpoint)
        self.assertEqual(len(submissions), 2)
        self.assertEqual(submissions[0], submissions[1])
