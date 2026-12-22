import pytest

from apiplatform.core.tracing import configure_tracing
from tests.platform import chat

pytest.importorskip("opentelemetry.instrumentation.fastapi", reason="needs the otel extra")


@pytest.mark.anyio
async def test_one_trace_covers_the_gateway_and_the_model_service(platform):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = configure_tracing(platform.platform.apps, exporter)
    _, acme = await platform.tenant()
    exporter.clear()
    assert (await acme.post("/v1/chat/completions", json=chat())).status_code == 200
    provider.force_flush()
    spans = {span.name: span for span in exporter.get_finished_spans()}
    edge, inner = spans["POST /v1/chat/completions"], spans["POST /internal/chat"]
    assert inner.context.trace_id == edge.context.trace_id
    assert inner.parent.span_id
