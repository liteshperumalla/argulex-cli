import json
from unittest import TestCase
from unittest.mock import patch

from backend.evaluate_scope import DEFAULT_CATALOG, evaluate, read_catalog, HERE
from backend.main import streamresponse, stream_argument
from backend.research_scope import scope_reason


class ScopeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = read_catalog(DEFAULT_CATALOG)
        cls.labels = json.loads((HERE / "scope_benchmark.json").read_text())

    def test_catalog_regression(self):
        self.assertGreaterEqual(len(self.cases), 2000)
        self.assertGreaterEqual(len(self.labels), 40)
        for result in evaluate(self.labels, self.cases):
            with self.subTest(id=result["id"]):
                self.assertTrue(result["passed"], result)

    def test_explicit_outside_questions_stop_before_retrieval_or_generation(self):
        import asyncio

        async def collect(response):
            return "".join([part async for part in response.body_iterator])

        with (
            patch("backend.main.get_case_metadata", return_value=self.cases),
            patch("backend.main.get_index") as index,
            patch("backend.main.check_research") as shields,
            patch("backend.main.create_generation_client") as model,
            patch("backend.main.record_generation") as metric,
        ):
            for row in self.labels:
                if row["expected"] is None:
                    continue
                with self.subTest(id=row["id"]):
                    response = streamresponse(row["question"], "azure")
                    self.assertEqual(response.headers["X-ArguLex-Retrieval"], "scope-abstained")
                    body = asyncio.run(collect(response))
                    self.assertIn("event: sources\ndata: []", body)
                    self.assertIn("event: abstention\ndata: " + json.dumps({"reason":row["expected"]}), body)
                    self.assertIn("event: close\ndata: complete", body)
            self.assertEqual(metric.call_count, sum(row["expected"] is not None for row in self.labels))
            index.assert_not_called()
            shields.assert_not_called()
            model.assert_not_called()

    def test_no_passages_returns_explicit_abstention_without_model(self):
        with patch("backend.main.create_generation_client") as model:
            events = "".join(stream_argument("Missing evidence", []))
        self.assertIn('event: abstention\ndata: {"reason": "no_sources"}', events)
        self.assertIn("event: close", events)
        model.assert_not_called()

    def test_date_uses_coverage_not_just_current_year(self):
        cases = {"1": {"dateFiled":"2015-01-01"}, "2":{"dateFiled":"2017-12-31"}}
        self.assertEqual(scope_reason("Find opinions filed in 2019.", cases, [], current_year=2026), "outside_date")
        self.assertIsNone(scope_reason("Find opinions filed in 2017.", cases, [], current_year=2026))
        self.assertIsNone(scope_reason("Find a contract that expires in 2099.", cases, [], current_year=2026))
