"""Optional manual, privacy-minimized Azure Monitor metrics.

No request/response bodies, URLs, document IDs, user identities, case names,
exception messages or prompts are recorded. No automatic instrumentation.
"""
import logging
import os
from pathlib import Path
from time import monotonic

from dotenv import dotenv_values

logger = logging.getLogger(__name__)

ROUTES = {
    "/app": "research_page",
    "/documents": "document_page",
    "/corpus": "corpus_status",
    "/streamresponse": "research",
    "/documents/extract": "document_extract",
    "/documents/language": "language_review",
    "/documents/archive": "archive_upload",
    "/documents/archive/{document_id}": "archive_document",
}
RETRIEVAL = frozenset({
    "azure-hybrid", "azure-no-keyword-matches", "local-hybrid",
    "azure-cloud-hybrid", "azure-cloud-no-keyword-matches", "azure-cloud-vector",
    "azure-cloud-vector-fallback",
    "local-fallback", "vector-fallback", "vector-only",
})
GENERATION = frozenset({"completed", "failed", "no_sources", "abstained"})
STATUS = frozenset({"2xx", "3xx", "4xx", "5xx", "incomplete"})
METHODS = frozenset({"GET", "POST", "DELETE"})


class Telemetry:
    def __init__(self, provider):
        self.provider = provider
        meter = provider.get_meter("argulex")
        self.requests = meter.create_counter("argulex.http.requests")
        self.duration = meter.create_histogram("argulex.http.duration", unit="ms")
        self.retrievals = meter.create_counter("argulex.rag.retrievals")
        self.retrieval_duration = meter.create_histogram("argulex.rag.retrieval.duration", unit="ms")
        self.generations = meter.create_counter("argulex.rag.generations")

    def http(self, route, method, status, elapsed):
        if route not in ROUTES.values() or method not in METHODS or status not in STATUS:
            return
        attrs = {"route": route, "method": method, "status": status}
        self.requests.add(1, attrs)
        self.duration.record(max(0, elapsed), attrs)

    def retrieval(self, backend, elapsed):
        if backend not in RETRIEVAL:
            return
        attrs = {"backend": backend}
        self.retrievals.add(1, attrs)
        self.retrieval_duration.record(max(0, elapsed), attrs)

    def generation(self, outcome):
        if outcome in GENERATION:
            self.generations.add(1, {"outcome": outcome})


_active = None


def _create_provider(connection):
    # The explicit metrics exporter avoids global provider configuration,
    # auto-instrumentation, tracing, logging, Live Metrics and request capture.
    from azure.monitor.opentelemetry.exporter import AzureMonitorMetricExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    exporter = AzureMonitorMetricExporter(
        connection_string=connection, disable_offline_storage=True,
    )
    reader = PeriodicExportingMetricReader(
        exporter, export_interval_millis=60_000, export_timeout_millis=10_000,
    )
    return MeterProvider(
        metric_readers=[reader],
        resource=Resource({"service.name":"argulex", "service.instance.id":"local-pilot"}),
        shutdown_on_exit=False,
    )


def start_telemetry():
    global _active
    if _active is not None:
        return True
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    enabled = os.environ.get("ARGULEX_TELEMETRY_ENABLED", config.get("ARGULEX_TELEMETRY_ENABLED") or "").lower().strip()
    if enabled != "true":
        return False
    connection = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", config.get("APPLICATIONINSIGHTS_CONNECTION_STRING") or "").strip()
    if not connection:
        logger.warning("Azure Monitor telemetry enabled but connection string is missing; continuing without telemetry.")
        return False
    provider = None
    try:
        provider = _create_provider(connection)
        _active = Telemetry(provider)
    except Exception:
        if provider is not None:
            try:
                provider.shutdown(timeout_millis=10_000)
            except Exception:
                pass
        logger.warning("Azure Monitor metric setup failed; continuing without telemetry.")
        return False
    logger.info("Azure Monitor aggregate metrics enabled (60-second export interval).")
    return True


def stop_telemetry():
    global _active
    active, _active = _active, None
    if active:
        try:
            active.provider.shutdown(timeout_millis=10_000)
        except Exception:
            logger.warning("Azure Monitor metric shutdown failed.")


def record_retrieval(backend, elapsed):
    if _active:
        try:
            _active.retrieval(backend, elapsed)
        except Exception:
            pass


def record_generation(outcome):
    if _active:
        try:
            _active.generation(outcome)
        except Exception:
            pass


class MetricsMiddleware:
    """Time the full ASGI HTTP response, including streaming completion."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        active = _active
        if not active or scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = monotonic()
        status = "incomplete"
        finished = False

        async def measured_send(message):
            nonlocal status, finished
            await send(message)
            if message["type"] == "http.response.start":
                group = message["status"] // 100
                status = f"{group}xx" if group in (2, 3, 4, 5) else "incomplete"
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                finished = True

        try:
            await self.app(scope, receive, measured_send)
        except Exception:
            status = "5xx"
            raise
        finally:
            # Only the framework's registered route template is used for
            # classification, never the URL path or query parameters.
            route = ROUTES.get(getattr(scope.get("route"), "path", None))
            if route:
                try:
                    active.http(route, scope.get("method"), status if finished or status == "5xx" else "incomplete", (monotonic() - started) * 1000)
                except Exception:
                    pass


if __name__ == "__main__":
    if not start_telemetry():
        raise SystemExit("Enable and configure Azure Monitor metrics first.")
    try:
        _active.http("research", "POST", "2xx", 50)
        _active.retrieval("azure-hybrid", 20)
        _active.generation("completed")
        flushed = _active.provider.force_flush(timeout_millis=10_000)
        print("Synthetic metric batch submitted to the exporter." if flushed else "Metric flush did not complete.")
        print("Confirm ingestion in Azure Application Insights Metrics; exporter flush alone is not proof.")
    finally:
        stop_telemetry()
