import asyncio
import time

import pytest

from forgeagent.llm import rerank
from forgeagent.tasks.objects import client
from forgeagent.telemetry import carrier, span


async def test_local_rerank(monkeypatch):
    def hit(symbol, path, score):
        return dict(symbol=symbol, path=path, score=score, signature=symbol, text="")

    items = [hit("read", "one", 0.04), hit("cancel", "one", 0.035), hit("reserve", "two", 0.032)]
    ranked, meta = await rerank.refine(items, "cancel")
    assert [x["symbol"] for x in ranked] == ["cancel", "reserve", "read"]
    assert meta["mode"] == "local-v1"
    with rerank._slot:
        assert (await rerank.refine(items, "cancel"))[1]["mode"] == "busy"

    def slow(*args):
        time.sleep(0.25)

    monkeypatch.setattr(rerank, "score", slow)
    result, meta = await rerank.refine(items, "cancel")
    assert result == items and meta["mode"] == "timeout"


def test_no_insecure_storage_endpoint(monkeypatch):
    monkeypatch.setenv("FORGEAGENT_S3_ENDPOINT", "http://objects.invalid")
    with pytest.raises(OSError, match="invalid object endpoint"):
        client()


async def test_trace_linkage(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from forgeagent import telemetry

    sink = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(sink))
    monkeypatch.setattr(telemetry, "tracer", lambda: provider.get_tracer("test"))
    monkeypatch.setenv("FORGEAGENT_OBSERVE", "1")
    with span("repair.submit"):
        parent = carrier()
    with span("repair.attempt", parent):
        with pytest.raises(ValueError), span("repair.tool", tool="read_file"):
            await asyncio.sleep(0)
            raise ValueError("secret text")
    rows = sink.get_finished_spans()
    assert len(rows) == 3 and len({r.context.trace_id for r in rows}) == 1
    assert rows[1].parent.span_id == rows[2].context.span_id
    assert not rows[1].events and "secret text" not in rows[1].to_json()
    monkeypatch.delenv("FORGEAGENT_OBSERVE")
    with span("disabled"):
        assert not carrier()
    assert len(sink.get_finished_spans()) == 3
