import json
import os
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.azure_language import analyze_text
from backend.main import app

ENDPOINT = "https://test-language.cognitiveservices.azure.com"
ENV = {"AZURE_LANGUAGE_ENDPOINT": ENDPOINT, "AZURE_LANGUAGE_KEY":"test-only"}


class LanguageTests(TestCase):
    def test_pii_redaction_does_not_return_raw_entity_values(self):
        text = "Email sample@example.invalid."
        raw_value = "sample@example.invalid"
        def handler(request):
            self.assertEqual(str(request.url), ENDPOINT + "/language/:analyze-text?api-version=2024-11-01")
            self.assertEqual(request.headers["Ocp-Apim-Subscription-Key"], "test-only")
            body = json.loads(request.content)
            self.assertEqual(body["kind"], "PiiEntityRecognition")
            self.assertTrue(body["parameters"]["loggingOptOut"])
            self.assertEqual(body["analysisInput"]["documents"][0]["text"], text)
            return httpx.Response(200,json={"kind":"PiiEntityRecognitionResults","results":{
                "documents":[{"id":"1","redactedText":"Email **********************.","entities":[
                    {"text":raw_value,"category":"Email","confidenceScore":0.99}
                ]}],"errors":[],"modelVersion":"mock-version"
            }})
        with patch.dict(os.environ,ENV), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = analyze_text(text,"pii",client=client)
        self.assertEqual(result["categories"],{"Email":1})
        self.assertNotIn(raw_value,json.dumps(result))

    def test_entities_return_semantic_labels(self):
        def handler(request):
            self.assertEqual(json.loads(request.content)["kind"],"EntityRecognition")
            return httpx.Response(200,json={"kind":"EntityRecognitionResults","results":{
                "documents":[{"id":"1","entities":[{"text":"Texas","category":"Location","type":"State","confidenceScore":0.9}]}],"errors":[]
            }})
        with patch.dict(os.environ,ENV), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=analyze_text("A location in Texas.","entities",client=client)
        self.assertEqual(result["entities"],[{"text":"Texas","category":"Location","type":"State","confidence":0.9}])

    def test_api_requires_consent_and_bounded_input(self):
        with patch("backend.azure_language.analyze_text") as mock, TestClient(app) as client:
            for body in [
                {"text":"Test"},
                {"text":"Test","consent":"yes"},
                {"text":"a"*5001,"consent":True},
                {"text":"Test","task":"unsupported","consent":True},
            ]:
                self.assertEqual(client.post("/documents/language",json=body).status_code,422)
            mock.assert_not_called()

    def test_api_does_not_cache_result(self):
        with patch("backend.azure_language.analyze_text",return_value={"detected_count":0}) as mock, TestClient(app) as client:
            response=client.post("/documents/language",json={"text":"Test","consent":True})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers["Cache-Control"],"no-store")
            mock.assert_called_once_with("Test","pii")
            self.assertIn("Entity and privacy review",client.get("/documents").text)

    def test_invalid_and_rate_limited_responses_are_safe(self):
        for status,expected in [(401,503),(403,503),(429,429),(500,502),(200,502)]:
            requests=[]
            def handler(request):
                requests.append(request)
                return httpx.Response(status,json={"message":"must not disclose provider error"})
            with patch.dict(os.environ,ENV), httpx.Client(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(HTTPException) as error:
                    analyze_text("Test","pii",client=client)
            self.assertEqual(error.exception.status_code,expected)
            self.assertNotIn("must not disclose",str(error.exception.detail))
            self.assertEqual(len(requests),1)

    def test_no_service_config_no_network(self):
        with patch.dict(os.environ,{"AZURE_LANGUAGE_ENDPOINT":"","AZURE_LANGUAGE_KEY":""}), httpx.Client(transport=httpx.MockTransport(lambda req: self.fail("unexpected call"))) as client:
            with self.assertRaises(HTTPException) as err:
                analyze_text("Test","pii",client=client)
        self.assertEqual(err.exception.status_code,503)
