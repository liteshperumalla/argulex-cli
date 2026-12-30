import json
import os
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from httpx import Client, MockTransport, Response
from llama_index.core.schema import Document, NodeWithScore
from openai import OpenAI

from backend.main import app, stream_argument


class ArgumentStreamTests(TestCase):
    def test_stream_includes_numbered_sources_and_preserves_text(self):
        index = Mock()
        index.as_retriever.return_value.retrieve.return_value = [
            NodeWithScore(node=Document(text="Opinion excerpt.", metadata={"case_folder": "42"}))
        ]
        cases = {
            "42": {
                "caseName": "Example v. Example",
                "absolute_url": "/opinion/42/example/",
            }
        }

        def groq_response(request):
            self.assertEqual(str(request.url), "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "openai/gpt-oss-20b")
            self.assertTrue(payload["stream"])
            self.assertIn("[1] Example v. Example (excerpt)\nOpinion excerpt.", payload["messages"][0]["content"])
            chunks = [
                [],
                [{"index": 0, "delta": {"reasoning": "Internal working"}, "finish_reason": None}],
                [{"index": 0, "delta": {"content": "See [1].\n"}, "finish_reason": None}],
                [{"index": 0, "delta": {"content": "Read the opinion."}, "finish_reason": None}],
                [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            ]
            events = [
                "data: " + json.dumps({
                    "id": "test", "created": 1, "object": "chat.completion.chunk",
                    "model": payload["model"], "choices": choices,
                }) + "\n\n"
                for choices in chunks
            ]
            return Response(
                200, headers={"Content-Type": "text/event-stream"},
                text="".join(events) + "data: [DONE]\n\n",
            )

        with (
            patch("backend.main.get_index", return_value=index),
            patch("backend.main.get_case_metadata", return_value=cases),
            patch.dict(os.environ, {
                "GROQ_API_KEY": "test-key", "ARGULEX_GENERATION_PROVIDER": "groq",
                "ARGULEX_GROQ_MODEL": "",
            }),
            patch("backend.groq_client.OpenAI", side_effect=lambda **kwargs: OpenAI(
                http_client=Client(transport=MockTransport(groq_response)), **kwargs
            )),
            TestClient(app) as client,
        ):
            response = client.get("/streamresponse", params={"prompt": "Example v. Example"})

        self.assertEqual(response.status_code, 200)
        source_event, text_event, next_event, completion, _ = response.text.split("\n\n")
        self.assertTrue(source_event.startswith("event: sources\n"))
        source, = json.loads(source_event.split("\ndata: ", 1)[1])
        self.assertEqual(source["number"], 1)
        self.assertEqual(source["passage"], "Opinion excerpt.")
        self.assertEqual(source["url"], "https://www.courtlistener.com/opinion/42/example/")
        self.assertEqual(text_event, "data: See [1].\ndata: ")
        self.assertEqual(next_event, "data: Read the opinion.")
        self.assertEqual(completion, "event: close\ndata: complete")
        case_filter, = index.as_retriever.call_args.kwargs["filters"].filters
        self.assertEqual((case_filter.key, case_filter.value), ("case_folder", "42"))

    def test_missing_cloud_key_keeps_sources_and_reports_configuration_error(self):
        with (
            patch("backend.main.get_index"),
            patch("backend.main.get_case_metadata", return_value={}),
            patch("backend.main.find_sources", return_value=[{
                "number": 1, "case_id": "42", "case_name": None, "passage": "Opinion excerpt."
            }]),
            patch.dict(os.environ, {"GROQ_API_KEY": "", "ARGULEX_GENERATION_PROVIDER": "groq"}),
            TestClient(app) as client,
        ):
            response = client.get("/streamresponse", params={"prompt": "Explain the opinion"})

        self.assertIn("event: sources", response.text)
        self.assertIn("event: generation_error\ndata: Set GROQ_API_KEY", response.text)
        self.assertNotIn("event: close", response.text)

    def test_rate_limit_keeps_sources_and_does_not_retry(self):
        requests = []

        def rate_limited(request):
            requests.append(request)
            return Response(429, json={"error": {"message": "Upstream quota reached"}})

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-key", "ARGULEX_GENERATION_PROVIDER": "groq"}),
            patch("backend.groq_client.OpenAI", side_effect=lambda **kwargs: OpenAI(
                http_client=Client(transport=MockTransport(rate_limited)), **kwargs
            )),
        ):
            events = list(stream_argument("Explain the opinion", [{
                "number": 1, "case_id": "42", "case_name": None, "passage": "Opinion excerpt."
            }]))

        self.assertEqual(len(requests), 1)
        self.assertIn("event: sources", events[0])
        self.assertIn("rate limit", events[1])
        self.assertNotIn("Upstream quota reached", events[1])

    def test_chat_update_accepts_json_without_form_dependencies(self):
        with TestClient(app) as client:
            self.assertEqual(client.post("/update", json=[]).status_code, 200)

    def test_named_outcome_prioritizes_the_opinion_disposition(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from backend.main import find_sources

        index = Mock()
        index.as_retriever.return_value.retrieve.return_value = [
            NodeWithScore(node=Document(
                text="An earlier case permitted discovery.", metadata={"case_folder": "42"}
            ))
        ]
        with TemporaryDirectory() as directory:
            opinion = Path(directory)
            (opinion / "opinion.txt").write_text(
                "The parties briefed the appeal. The district court's judgment is affirmed.",
                encoding="utf-8",
            )
            hits = find_sources("What did the court decide in Example vs. Example?", index, {
                "42": {"caseName": "Example v. Example", "_opinion_directory": opinion}
            })

        self.assertEqual(hits[0]["kind"], "disposition")
        self.assertIn("judgment is affirmed", hits[0]["passage"])
        self.assertEqual(hits[1]["kind"], "excerpt")

    def test_browser_page_and_post_stream(self):
        with (
            patch("backend.main.get_index"),
            patch("backend.main.get_case_metadata", return_value={}),
            patch("backend.main.find_sources", return_value=[]),
            TestClient(app) as client,
        ):
            page = client.get("/app")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Case research", page.text)
            response = client.post("/streamresponse", json={"prompt": "What was the holding?"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("event: close", response.text)
            self.assertEqual(
                client.post("/streamresponse", json={"prompt": " "}).status_code, 422
            )

    def test_provider_menu_routes_each_request_to_the_selected_endpoint(self):
        providers = {
            "openrouter": (
                "OPENROUTER_API_KEY", "ARGULEX_OPENROUTER_MODEL", "google/gemma-4-31b-it:free",
                "https://openrouter.ai/api/v1/chat/completions",
            ),
            "gemini": (
                "GEMINI_API_KEY", "ARGULEX_GEMINI_MODEL", "gemini-3.5-flash-lite",
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            ),
            "gemini-pro": (
                "GEMINI_API_KEY", "ARGULEX_GEMINI_PRO_MODEL", "gemini-3.1-pro-preview",
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            ),
        }
        for provider, (key, model_key, model, endpoint) in providers.items():
            with self.subTest(provider=provider):
                observed = []

                def answer(request):
                    payload = json.loads(request.content)
                    observed.append((str(request.url), request.headers["Authorization"], payload["model"]))
                    return Response(
                        200,
                        headers={"Content-Type": "text/event-stream"},
                        text='data: {"choices":[{"index":0,"delta":{"content":"See [1]."},'
                             '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
                    )

                with (
                    patch.dict(os.environ, {
                        key: f"{provider}-test-key", model_key: "", "ARGULEX_GENERATION_PROVIDER": "groq",
                    }),
                    patch("backend.providers.OpenAI", side_effect=lambda **kwargs: OpenAI(
                        http_client=Client(transport=MockTransport(answer)), **kwargs
                    )),
                    patch("backend.main.get_index"),
                    patch("backend.main.get_case_metadata", return_value={}),
                    patch("backend.main.find_sources", return_value=[{
                        "number": 1, "case_id": "42", "case_name": None, "passage": "Opinion excerpt.",
                    }]),
                    TestClient(app) as client,
                ):
                    response = client.post("/streamresponse", json={
                        "prompt": "Explain the opinion", "provider": provider,
                    })

                self.assertEqual(observed, [(endpoint, f"Bearer {provider}-test-key", model)])
                self.assertIn("event: sources", response.text)
                self.assertIn("data: See [1].", response.text)
                self.assertIn("event: close", response.text)

    def test_unknown_provider_is_rejected_before_retrieval(self):
        with patch("backend.main.get_index") as index, TestClient(app) as client:
            response = client.post("/streamresponse", json={
                "prompt": "Explain the opinion", "provider": "other",
            })

        self.assertEqual(response.status_code, 422)
        index.assert_not_called()

    def test_authority_card_resolves_citation_and_keeps_verbatim_evidence(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from backend.main import find_sources

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "opinion.txt").write_text(
                "The petitioner appeals the dismissal of her petition. "
                "We have previously held that an earlier case merits relief. "
                "We hold that the petition is untimely. "
                "The judgment is affirmed.",
                encoding="utf-8",
            )
            cases = {"42": {
                "caseName": "Example v. Example", "citation": ["123 F.4th 456"],
                "absolute_url": "/opinion/42/example/", "status": "Published",
                "_opinion_directory": directory,
            }}
            index = Mock()
            index.as_retriever.return_value.retrieve.return_value = []
            with (
                patch("backend.main.get_index", return_value=index),
                patch("backend.main.get_case_metadata", return_value=cases),
                patch.dict(os.environ, {"GROQ_API_KEY": "", "ARGULEX_GENERATION_PROVIDER": "groq"}),
                TestClient(app) as client,
            ):
                response = client.post("/streamresponse", json={
                    "prompt": "What did the court decide in 123 F.4th 456?", "provider": "groq",
                })

            frames = response.text.split("\n\n")
            card_event = next(frame for frame in frames if frame.startswith("event: authority\n"))
            card = json.loads(card_event.split("\ndata: ", 1)[1])
            self.assertEqual(card["case_id"], "42")
            self.assertEqual(card["publication_status"], "Published")
            self.assertEqual(card["passages"]["holding"]["passage"], "We hold that the petition is untimely.")
            self.assertEqual(card["passages"]["disposition"]["passage"], "The judgment is affirmed.")
            self.assertIn("appeals the dismissal", card["passages"]["posture"]["passage"])
            self.assertIn("event: generation_error", response.text)
            self.assertEqual(find_sources("What did the court decide in 123 F.4th 456?", index, cases)[0]["case_id"], "42")

    def test_question_about_proceeding_on_appeal_prioritizes_the_disposition(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from backend.main import find_sources

        index = Mock()
        index.as_retriever.return_value.retrieve.return_value = []
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "opinion.txt").write_text(
                "The petitioner sought a stay. For the foregoing reasons, the appeal is dismissed.",
                encoding="utf-8",
            )
            hits = find_sources(
                "Did the court allow the appeal to proceed in Example v. Example?",
                index, {"42": {"caseName": "Example v. Example", "_opinion_directory": path}},
            )
        self.assertEqual(hits[0]["kind"], "disposition")
        self.assertIn("appeal is dismissed", hits[0]["passage"])

    def test_hybrid_retrieval_adds_lexical_evidence_within_the_named_case(self):
        from backend.hybrid_search import KeywordSearch
        from backend.main import find_sources

        collection = Mock()
        collection.get.side_effect = [{
            "ids": ["42:1", "43:1"],
            "documents": ["The agreed settlement did not waive exhaustion.", "Exhaustion applies."],
            "metadatas": [{"case_folder": "42"}, {"case_folder": "43"}],
        }, {"ids": []}]
        index = Mock()
        index.as_retriever.return_value.retrieve.return_value = [
            NodeWithScore(node=Document(id_="42:0", text="Procedural history.", metadata={"case_folder": "42"})),
        ]
        sources = find_sources(
            "Was exhaustion waived in Example v. Example?", index,
            {"42": {"caseName": "Example v. Example"}}, keywords=KeywordSearch(collection),
        )
        self.assertEqual([source["case_id"] for source in sources], ["42", "42"])
        self.assertIn("did not waive exhaustion", sources[1]["passage"])

    def test_azure_stream_uses_the_resource_endpoint_and_deployment_name(self):
        calls = []

        def stream(request):
            payload = json.loads(request.content)
            calls.append((str(request.url), request.headers["Authorization"], payload["model"]))
            return Response(
                200, headers={"Content-Type": "text/event-stream"},
                text='data: {"choices":[{"index":0,"delta":{"content":"See [1]."},'
                     '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )

        with (
            patch.dict(os.environ, {
                "AZURE_OPENAI_ENDPOINT": "https://argulex-test.openai.azure.com/openai/v1/",
                "AZURE_OPENAI_API_KEY": "azure-test-key",
                "ARGULEX_AZURE_DEPLOYMENT": "argulex-reasoning",
            }),
            patch("backend.providers.OpenAI", side_effect=lambda **kwargs: OpenAI(
                http_client=Client(transport=MockTransport(stream)), **kwargs
            )),
            patch("backend.main.get_index"),
            patch("backend.main.get_case_metadata", return_value={}),
            patch("backend.main.find_sources", return_value=[{
                "number": 1, "case_id": "42", "case_name": "Example v. Example", "passage": "Opinion excerpt.",
            }]),
            TestClient(app) as client,
        ):
            response = client.post("/streamresponse", json={"prompt": "Explain this opinion", "provider": "azure"})

        self.assertEqual(calls, [(
            "https://argulex-test.openai.azure.com/openai/v1/chat/completions",
            "Bearer azure-test-key", "argulex-reasoning",
        )])
        self.assertIn("data: See [1].", response.text)
        self.assertIn("event: close", response.text)

    def test_azure_rejects_an_endpoint_outside_the_expected_azure_domain(self):
        from backend.providers import ProviderConfigurationError, create_generation_client

        with (
            patch.dict(os.environ, {
                "AZURE_OPENAI_ENDPOINT": "https://argulex-test.openai.azure.com.example.org",
                "AZURE_OPENAI_API_KEY": "azure-test-key",
                "ARGULEX_AZURE_DEPLOYMENT": "argulex-reasoning",
            }),
            patch("backend.providers.OpenAI") as factory,
            self.assertRaises(ProviderConfigurationError),
        ):
            create_generation_client("azure")
        factory.assert_not_called()


class RetrievalDiagnosticsTests(TestCase):
    def test_stream_reports_azure_success_empty_result_and_fallback(self):
        from httpx import ReadTimeout
        from backend.azure_search import AzureKeywordSearch

        index = Mock()
        index.as_retriever.return_value.retrieve.return_value = []
        passage = NodeWithScore(node=Document(text="Court passage.", metadata={"case_folder": "42"}))
        cases = {"42": {"caseName": "Example"}}
        search = AzureKeywordSearch("argulex-us-appellate-v3")
        local = Mock()
        local.retrieve.return_value = []
        scenarios = [
            ([passage], None, "azure-hybrid"),
            ([], None, "azure-no-keyword-matches"),
            (None, ReadTimeout("timed out"), "local-fallback"),
        ]
        for hits, error, expected in scenarios:
            with (
                self.subTest(mode=expected),
                patch("backend.main.get_index", return_value=index),
                patch("backend.main.get_case_metadata", return_value=cases),
                patch("backend.main.get_keyword_search", return_value=search),
                patch("backend.main.keyword_search", return_value=local),
                patch.object(search, "retrieve", return_value=hits, side_effect=error),
                patch("backend.main.stream_argument", return_value=iter(["event: close\ndata: complete\n\n"])),
                TestClient(app) as client,
            ):
                response = client.post("/streamresponse", json={"prompt": "Explain the rule"})
                self.assertEqual(response.headers["X-ArguLex-Retrieval"], expected)

    def test_hybrid_stream_sends_five_numbered_sources(self):
        from backend.providers import ProviderConfigurationError

        index = Mock()
        passages = [
            NodeWithScore(node=Document(
                id_=str(number), text=f"Passage {number}", metadata={"case_folder": "42"}
            ))
            for number in range(7)
        ]
        index.as_retriever.return_value.retrieve.return_value = passages
        search = Mock()
        search.retrieve.return_value = passages
        with (
            patch("backend.main.get_index", return_value=index),
            patch("backend.main.get_case_metadata", return_value={}),
            patch("backend.main.get_keyword_search", return_value=search),
            patch("backend.main.create_generation_client", side_effect=ProviderConfigurationError("test")),
            TestClient(app) as client,
        ):
            response = client.post("/streamresponse", json={"prompt": "Explain the rule"})
        self.assertEqual(response.status_code, 200)
        first_event = response.text.split("\n\n", 1)[0]
        sources = json.loads(first_event.split("\ndata: ", 1)[1])
        self.assertEqual([source["number"] for source in sources], [1, 2, 3, 4, 5])


class BenchmarkCitationTests(TestCase):
    def test_known_grouped_duplicate_and_unknown_citations(self):
        from backend.evaluate_retrieval import check_citations

        result = check_citations("See [1, 3], [1], and [99]. Also [2020 WL 555].", [
            {"number": 1}, {"number": 2}, {"number": 3},
        ])
        self.assertEqual(result, ([1, 3], [99]))
        self.assertEqual(check_citations("The excerpts cannot answer this.", []), ([], []))


class PhraseRankingTests(TestCase):
    def test_hybrid_promotes_explicit_legal_phrase_over_broad_overlap(self):
        from backend.hybrid_search import fuse_rankings

        broad = NodeWithScore(node=Document(id_="broad", text="A procedural default exception."))
        precise = NodeWithScore(node=Document(
            id_="precise", text="A fundamental miscarriage of justice overcame the bar."
        ))
        for prompt in ('the miscarriage-of-justice exception', '"miscarriage of justice"'):
            with self.subTest(prompt=prompt):
                results = fuse_rankings([broad], [broad, precise], 2, prompt=prompt)
                self.assertEqual([hit.node.node_id for hit in results], ["precise", "broad"])
        results = fuse_rankings([broad], [broad, precise], 2, prompt="Explain procedural default")
        self.assertEqual([hit.node.node_id for hit in results], ["broad", "precise"])


class LabeledCitationTests(TestCase):
    def test_scores_only_cited_passages_from_the_expected_case(self):
        from backend.evaluate_retrieval import labeled_citation_hits

        label = {"case_id": "42", "evidence": "Appeal dismissed"}
        sources = [
            {"number": 1, "case_id": "42", "passage": "The court considered the appeal."},
            {"number": 2, "case_id": "43", "passage": "Appeal dismissed."},
            {"number": 3, "case_id": "42", "passage": "Appeal dismissed."},
        ]
        self.assertEqual(labeled_citation_hits(label, sources, [1, 2]), (True, False))
        self.assertEqual(labeled_citation_hits(label, sources, [2]), (False, False))
        self.assertEqual(labeled_citation_hits(label, sources, [3]), (True, True))
        self.assertEqual(labeled_citation_hits({}, sources, [3]), (None, None))


class AppConfigurationTests(TestCase):
    def test_free_tier_cache_retains_last_valid_limit(self):
        from types import ModuleType
        from backend.app_config import PassageLimit

        # Supply the optional SDK's exception type without needing Azure credentials.
        errors = ModuleType("azure.core.exceptions")
        errors.AzureError = type("AzureError", (Exception,), {})
        limit = PassageLimit()
        with (
            patch.dict("sys.modules", {"azure.core.exceptions": errors}),
            patch.dict(os.environ, {"AZURE_APPCONFIG_CONNECTION_STRING": "test"}),
            patch("backend.app_config._read_limit", side_effect=[4, errors.AzureError(), 20]) as read,
            patch("backend.app_config.monotonic", return_value=10) as clock,
        ):
            self.assertEqual(limit.get(), 4)
            clock.return_value = 20
            self.assertEqual(limit.get(), 4)
            read.assert_called_once_with("test")
            clock.return_value = 310
            self.assertEqual(limit.get(), 4)
            clock.return_value = 610
            self.assertEqual(limit.get(), 4)
            self.assertEqual(read.call_count, 3)

    def test_unconfigured_store_uses_local_default(self):
        from backend.app_config import PassageLimit

        with (
            patch.dict(os.environ, {"AZURE_APPCONFIG_CONNECTION_STRING": ""}),
            patch("backend.app_config._read_limit") as read,
        ):
            self.assertEqual(PassageLimit().get(), 5)
        read.assert_not_called()
