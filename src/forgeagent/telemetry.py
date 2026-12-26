"""Opt-in loopback OTLP. Never export payloads, stack traces, paths or credentials."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from opentelemetry import trace
from opentelemetry.metrics import Counter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

counter: Counter | None = None


@lru_cache(maxsize=1)
def tracer() -> trace.Tracer:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource({"service.name": "forgeagent"})
    global counter
    endpoint = f"http://127.0.0.1:{int(os.getenv('FORGEAGENT_OTLP_PORT', '54318'))}"
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=endpoint + "/v1/metrics", timeout=1),
        export_interval_millis=5000,
    )
    meter = MeterProvider(resource=resource, metric_readers=[reader])
    counter = meter.get_meter("forgeagent").create_counter("forgeagent_operations")
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint=endpoint + "/v1/traces", timeout=1),
            schedule_delay_millis=500,
        )
    )
    return provider.get_tracer("forgeagent")


def carrier() -> str:
    data: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(data)
    return data.get("traceparent", "")


@contextmanager
def span(name: str, parent: str = "", tool: str = "") -> Iterator[None]:
    if os.getenv("FORGEAGENT_OBSERVE") != "1":
        yield
        return
    ctx = TraceContextTextMapPropagator().extract({"traceparent": parent}) if parent else None
    with tracer().start_as_current_span(
        name, context=ctx, record_exception=False, set_status_on_exception=False
    ) as current:
        if tool:
            current.set_attribute("tool.name", tool)
        outcome = "ok"
        try:
            yield
        except BaseException:
            outcome = "error"
            current.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            if counter is not None:
                counter.add(1, {"operation": name, "outcome": outcome})
