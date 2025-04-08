"""Optional distributed tracing with OpenTelemetry.

Tracing is off unless the proxy is started with ``--otel`` and the
``otel`` extra is installed (``pip install "caching-proxy[otel]"``). When it
is on, every proxied request becomes a server span and every origin request
a child client span, with the W3C ``traceparent`` header propagated in both
directions, so a slow request can be broken down into cache lookup, waiting
on a shared fetch and origin latency in Jaeger, Tempo, OpenObserve or any
OTLP backend.

The proxy talks to tracing only through :class:`Tracing`, so it runs
unchanged, at no cost, when OpenTelemetry is not installed.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from typing import Any

from caching_proxy import __version__

SERVICE_NAME = "caching-proxy"


class Tracing:
    """A thin seam over an OpenTelemetry tracer; a no-op when none is given."""

    def __init__(
        self,
        tracer: Any = None,
        *,
        extract: Callable[[Mapping[str, str]], Any] | None = None,
        inject: Callable[[MutableMapping[str, str]], None] | None = None,
        server_kind: Any = None,
        client_kind: Any = None,
        shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._tracer = tracer
        self._shutdown = shutdown
        self._extract = extract
        self._inject = inject
        self._server_kind = server_kind
        self._client_kind = client_kind

    @property
    def enabled(self) -> bool:
        return self._tracer is not None

    @classmethod
    def from_opentelemetry(cls) -> Tracing:
        """Use the globally configured OpenTelemetry tracer provider."""
        from opentelemetry import propagate, trace

        provider = trace.get_tracer_provider()
        return cls(
            provider.get_tracer("caching_proxy", __version__),
            extract=lambda carrier: propagate.extract(dict(carrier)),
            inject=propagate.inject,
            server_kind=trace.SpanKind.SERVER,
            client_kind=trace.SpanKind.CLIENT,
            shutdown=_flush_and_shut_down(provider),
        )

    def close(self) -> None:
        """Export any spans still buffered and stop the exporter.

        The SDK batches spans and sends them in the background, so without
        this a container that stops right after a burst of requests would
        drop the last batch. Blocking; call it from a worker thread.
        """
        if self._shutdown is not None:
            shutdown, self._shutdown = self._shutdown, None
            shutdown()

    @contextlib.contextmanager
    def server_span(
        self, name: str, headers: Mapping[str, str], attributes: Mapping[str, Any]
    ) -> Iterator[Any]:
        """A span for one incoming request, continuing the caller's trace if it sent one."""
        if self._tracer is None:
            yield None
            return
        context = self._extract(headers) if self._extract else None
        with self._tracer.start_as_current_span(
            name, context=context, kind=self._server_kind, attributes=dict(attributes)
        ) as span:
            yield span

    @contextlib.contextmanager
    def client_span(self, name: str, attributes: Mapping[str, Any]) -> Iterator[Any]:
        """A span for one request to the origin, a child of the current span."""
        if self._tracer is None:
            yield None
            return
        with self._tracer.start_as_current_span(
            name, kind=self._client_kind, attributes=dict(attributes)
        ) as span:
            yield span

    def inject(self, headers: list[tuple[str, str]]) -> None:
        """Add trace-context headers (``traceparent``...) for the current span."""
        if self._tracer is None or self._inject is None:
            return
        carrier: dict[str, str] = {}
        self._inject(carrier)
        lowered = {name.lower() for name in carrier}
        headers[:] = [(n, v) for n, v in headers if n.lower() not in lowered]
        headers.extend(carrier.items())


def _flush_and_shut_down(provider: Any) -> Callable[[], None] | None:
    """A callable that flushes and shuts down ``provider``, if it supports that.

    The API's default provider (no SDK installed or configured) has neither
    method, and then there is nothing to flush.
    """
    flush = getattr(provider, "force_flush", None)
    stop = getattr(provider, "shutdown", None)
    if flush is None and stop is None:
        return None

    def shut_down() -> None:
        if flush is not None:
            flush()
        if stop is not None:
            stop()

    return shut_down


def setup_opentelemetry() -> None:
    """Install an SDK tracer provider that exports spans over OTLP/HTTP.

    The exporter is configured by the standard ``OTEL_EXPORTER_OTLP_*``
    environment variables (endpoint, headers...), and ``OTEL_SERVICE_NAME``
    overrides the service name.

    Raises:
        RuntimeError: if the ``otel`` extra is not installed.
    """
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        raise RuntimeError(
            'Tracing needs the otel extra: pip install "caching-proxy[otel]"'
        ) from exc

    provider = TracerProvider(
        resource=Resource.create({"service.name": SERVICE_NAME, "service.version": __version__})
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
