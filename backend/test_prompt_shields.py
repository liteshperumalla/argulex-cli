from unittest import TestCase
from unittest.mock import MagicMock, patch
from fastapi import HTTPException

from backend import prompt_shields as shields
from backend.main import streamresponse

ENDPOINT = "https://argulex-content-safety.cognitiveservices.azure.com"

class ShieldsTests(TestCase):
    def test_disabled_has_no_network(self):
        with patch.object(shields,"configuration",return_value=None), patch.object(shields,"analyze") as analyze:
            shields.check_research("Public question",["Excerpt"])
            analyze.assert_not_called()

    def test_blocks_user_and_document_attack(self):
        for result in ((True,[False]), (False,[True])):
            with patch.object(shields,"configuration",return_value=ENDPOINT), patch.object(shields,"analyze",return_value=result):
                with self.assertRaises(HTTPException) as error:
                    shields.check_research("Public question",["Excerpt"])
                self.assertEqual(error.exception.status_code,422)

    def test_does_not_truncate_evidence(self):
        with self.assertRaises(HTTPException) as error:
            shields.analyze(ENDPOINT,"Question",["x"*10001])
        self.assertEqual(error.exception.status_code,422)

    def test_no_generation_when_guard_raises(self):
        with patch("backend.main.get_case_metadata",return_value={}), patch("backend.main.get_index"), patch(
            "backend.main.get_keyword_search",return_value=None), patch("backend.main.find_sources",return_value=[{
                "number":1,"case_name":"Synthetic","case_id":"1","passage":"Evidence"}]), patch(
            "backend.main.check_research",side_effect=HTTPException(422,"Blocked")), patch("backend.main.stream_argument") as generate:
            with self.assertRaises(HTTPException):
                streamresponse("Question")
            generate.assert_not_called()

    def test_configuration_rejects_untrusted_destination(self):
        with patch.dict("os.environ",{"ARGULEX_PROMPT_SHIELDS_ENABLED":"true","AZURE_CONTENT_SAFETY_ENDPOINT":"https://evil.example"}):
            with self.assertRaises(HTTPException):
                shields.configuration()

    def test_api_response_requires_bool_and_matching_documents(self):
        for payload in (
            {"userPromptAnalysis":{"attackDetected":False},"documentsAnalysis":[]},
            {"userPromptAnalysis":{"attackDetected":"false"},"documentsAnalysis":[{"attackDetected":False}]},
        ):
            response=MagicMock(status_code=200)
            response.json.return_value=payload
            client=MagicMock()
            client.__enter__.return_value.post.return_value=response
            with patch("azure.identity.AzureCliCredential"), patch.object(shields,"hosted_mode",return_value=False), patch.object(shields.httpx,"Client",return_value=client):
                with self.assertRaises(HTTPException) as error:
                    shields.analyze(ENDPOINT,"Question",["Excerpt"])
                self.assertEqual(error.exception.status_code,503)
