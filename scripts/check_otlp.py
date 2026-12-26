"""Loopback receiver for the isolated rehearsal. Retain only operation names."""

import time
from collections import defaultdict
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


@contextmanager
def receiver():
    names = defaultdict(set)
    metrics = set()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/traces":
                for resource in ExportTraceServiceRequest.FromString(payload).resource_spans:
                    for scope in resource.scope_spans:
                        for span in scope.spans:
                            names[span.trace_id].add(span.name)
            elif self.path == "/v1/metrics":
                for resource in ExportMetricsServiceRequest.FromString(payload).resource_metrics:
                    for scope in resource.scope_metrics:
                        metrics.update(m.name for m in scope.metrics)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
            for _ in range(20):
                if (
                    any(
                        {"repair.submit", "repair.attempt", "repair.tool"} <= v
                        for v in list(names.values())
                    )
                    and "forgeagent_operations" in metrics
                ):
                    print("OTLP linked submit, worker and tool; metrics received", flush=True)
                    return
                time.sleep(0.5)
            raise AssertionError("missing linked trace or metrics")
        finally:
            server.shutdown()
            thread.join()
