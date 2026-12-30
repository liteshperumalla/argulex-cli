import base64
import io
import os
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from backend.document_intelligence import (
    DocumentError, MAX_BYTES, azure_extract, extract_document,
)
from backend.main import app

ENDPOINT = "https://example.cognitiveservices.azure.com"
ENV = {"AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT": ENDPOINT, "AZURE_DOCUMENT_INTELLIGENCE_KEY": "test-only"}


def pdf(pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class DocumentTests(TestCase):
    def test_local_extraction_is_default_and_does_not_call_cloud(self):
        with patch("backend.document_intelligence.azure_extract") as azure, TestClient(app) as client:
            response = client.post("/documents/extract", content=pdf(3), headers={"Content-Type": "application/pdf"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["page_count"], 3)
            self.assertEqual(response.json()["empty_pages"], [1, 2, 3])
            self.assertEqual(response.headers["cache-control"], "no-store")
            azure.assert_not_called()

    def test_azure_rejects_long_pdf_before_cloud(self):
        with patch("backend.document_intelligence.azure_extract") as azure, TestClient(app) as client:
            response = client.post("/documents/extract?mode=azure", content=pdf(3), headers={"Content-Type":"application/pdf"})
            self.assertEqual(response.status_code, 422)
            azure.assert_not_called()

    def test_local_and_azure_reject_invalid_input(self):
        with TestClient(app) as client:
            self.assertEqual(client.post("/documents/extract", content=b"test").status_code, 415)
            self.assertEqual(client.post("/documents/extract", content=b"invalid", headers={"Content-Type":"application/pdf"}).status_code, 422)
            self.assertEqual(client.post("/documents/extract", content=b"x" * (MAX_BYTES + 1), headers={"Content-Type":"application/pdf"}).status_code, 413)
            self.assertEqual(client.get("/documents").status_code, 200)

    def test_azure_polls_and_returns_pages_and_tables(self):
        data = pdf(2)
        operation = ENDPOINT + "/documentintelligence/documentModels/prebuilt-layout/analyzeResults/example?api-version=2024-11-30"
        requests = []
        def handler(request):
            requests.append(request)
            self.assertEqual(request.headers["Ocp-Apim-Subscription-Key"], "test-only")
            if request.method == "POST":
                import json
                self.assertEqual(base64.b64decode(json.loads(request.content)["base64Source"]), data)
                self.assertEqual(request.url.params["pages"], "1-2")
                return httpx.Response(202, headers={"Operation-Location": operation})
            self.assertEqual(str(request.url), operation)
            if len(requests) == 2:
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(200, json={"status":"succeeded","analyzeResult":{
                "pages":[{"pageNumber":1,"lines":[{"content":"First page"}]},{"pageNumber":2,"lines":[{"content":"Second page"}]}],
                "tables":[{"boundingRegions":[{"pageNumber":2}],"cells":[{"rowIndex":0,"columnIndex":0,"content":"Example"}]}],
            }})
        with patch.dict(os.environ, ENV), patch("backend.document_intelligence.time.sleep"), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            pages, tables = azure_extract(data, 2, client=client)
        self.assertEqual(pages[1], {"page":2, "text":"Second page"})
        self.assertEqual(tables[0]["cells"][0]["text"], "Example")
        self.assertEqual(len(requests), 3)

    def test_azure_rejects_untrusted_poll_url(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(202, headers={"Operation-Location":"https://example.org/operation"})
        with patch.dict(os.environ, ENV), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(DocumentError):
                azure_extract(pdf(), 1, client=client)
        self.assertEqual(len(requests), 1)

    def test_azure_does_not_retry_chargeable_submission(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(429)
        with patch.dict(os.environ, ENV), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(DocumentError) as error:
                azure_extract(pdf(), 1, client=client)
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(len(requests), 1)

    def test_incomplete_result_rejected(self):
        operation = ENDPOINT + "/documentintelligence/documentModels/prebuilt-layout/analyzeResults/example"
        def handler(request):
            if request.method == "POST":
                return httpx.Response(202, headers={"Operation-Location": operation})
            return httpx.Response(200, json={"status":"succeeded","analyzeResult":{"pages":[{"pageNumber":1}]}})
        with patch.dict(os.environ, ENV), patch("backend.document_intelligence.time.sleep"), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(DocumentError):
                azure_extract(pdf(2), 2, client=client)
