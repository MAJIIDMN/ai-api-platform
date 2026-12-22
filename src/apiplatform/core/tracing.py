"""Optional OpenTelemetry traces (extra: `otel`). The exporter reads the standard OTEL_* variables."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI


def configure_tracing(apps: dict[str, FastAPI], exporter: Any = None) -> Any:
    """Trace requests to `apps` and the HTTP calls they make. Returns the tracer provider."""
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        raise ValueError("APIPLATFORM_OTEL needs the otel extra: uv sync --extra otel") from e
    name = "ai-api-platform" if len(apps) > 1 else f"ai-api-platform-{next(iter(apps))}"
    provider = TracerProvider(resource=Resource.create({"service.name": name}))
    provider.add_span_processor(BatchSpanProcessor(exporter or OTLPSpanExporter()))
    for app in apps.values():
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider, excluded_urls="healthz,metrics"
        )
    # In all-in-one mode calls skip HTTP and the spans nest through the current context instead.
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    return provider
