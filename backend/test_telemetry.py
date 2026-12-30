import os
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from backend import telemetry
from backend.main import app, stream_argument


def metrics(reader):
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


class TelemetryTests(TestCase):
    def test_disabled_never_uses_exporter(self):
        with patch.dict(os.environ, {"ARGULEX_TELEMETRY_ENABLED":"false"}), patch("backend.telemetry._create_provider") as create, patch.object(telemetry,"_active",None):
            self.assertFalse(telemetry.start_telemetry())
            create.assert_not_called()

    def test_enabled_without_connection_is_nonfatal(self):
        with patch.dict(os.environ, {"ARGULEX_TELEMETRY_ENABLED":"true","APPLICATIONINSIGHTS_CONNECTION_STRING":""}), patch("backend.telemetry._create_provider") as create, patch.object(telemetry,"_active",None):
            self.assertFalse(telemetry.start_telemetry())
            create.assert_not_called()

    def test_export_failure_is_nonfatal_and_does_not_log_error_text(self):
        env={"ARGULEX_TELEMETRY_ENABLED":"true","APPLICATIONINSIGHTS_CONNECTION_STRING":"test-only"}
        with patch.dict(os.environ, env), patch("backend.telemetry._create_provider",side_effect=RuntimeError("secret provider detail")), patch.object(telemetry,"_active",None), self.assertLogs("backend.telemetry","WARNING") as captured:
            self.assertFalse(telemetry.start_telemetry())
        self.assertNotIn("secret provider detail",str(captured.output))

    def test_only_fixed_labels_are_recorded(self):
        reader=InMemoryMetricReader()
        provider=MeterProvider(metric_readers=[reader],shutdown_on_exit=False)
        try:
            t=telemetry.Telemetry(provider)
            t.http("research","POST","2xx",100)
            t.http("sensitive path","POST","2xx",100)
            t.http("research","sensitive method","2xx",100)
            t.retrieval("azure-hybrid",20)
            t.retrieval("sensitive prompt",20)
            t.generation("completed")
            t.generation("sensitive content")
            result=metrics(reader)
            self.assertEqual(result["argulex.http.requests"][0].attributes,{"route":"research","method":"POST","status":"2xx"})
            self.assertEqual(result["argulex.http.requests"][0].value,1)
            self.assertEqual(len(result["argulex.http.requests"]),1)
            self.assertEqual(result["argulex.rag.retrievals"][0].attributes,{"backend":"azure-hybrid"})
            self.assertEqual(result["argulex.rag.generations"][0].attributes,{"outcome":"completed"})
            self.assertNotIn("sensitive",str(result))
        finally:
            provider.shutdown()

    def test_middleware_excludes_query_strings_and_ids(self):
        reader=InMemoryMetricReader()
        provider=MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
        t=telemetry.Telemetry(provider)
        doc_id="12345678-1234-1234-1234-1234567890ab"
        env={"AZURE_KEY_VAULT_URL":"","ARGULEX_KEY_VAULT_SECRETS":"","ARGULEX_TELEMETRY_ENABLED":"false"}
        try:
            with patch.dict(os.environ,env),patch.object(telemetry,"_active",t),patch("backend.main.start_telemetry"),patch("backend.main.stop_telemetry"),patch("backend.blob_storage._require_local"),patch("backend.blob_storage.retrieve_pdf",return_value=b"%PDF-synthetic"),TestClient(app) as client:
                self.assertEqual(client.get("/documents/archive/"+doc_id+"?secret=private-query").status_code,200)
                self.assertEqual(client.get("/missing-private-route").status_code,404)
            result=metrics(reader)
            point,=result["argulex.http.requests"]
            self.assertEqual(point.attributes,{"route":"archive_document","method":"GET","status":"2xx"})
            self.assertNotIn("private-query",str(result))
            self.assertNotIn(doc_id,str(result))
            self.assertNotIn("missing-private-route",str(result))
        finally:
            provider.shutdown()

    def test_no_sources_generation_count(self):
        with patch("backend.main.record_generation") as record:
            list(stream_argument("private test prompt",[]))
            record.assert_called_once_with("no_sources")

    def test_lifespan_telemetry_start_and_stop(self):
        env={"AZURE_KEY_VAULT_URL":"","ARGULEX_KEY_VAULT_SECRETS":""}
        with patch.dict(os.environ,env),patch("backend.main.start_telemetry") as start,patch("backend.main.stop_telemetry") as stop:
            with TestClient(app) as client:
                self.assertEqual(client.get("/").status_code,200)
                start.assert_called_once()
                stop.assert_not_called()
            stop.assert_called_once()
