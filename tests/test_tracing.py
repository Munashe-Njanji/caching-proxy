from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, MutableMapping
from typing import Any

import pytest

from caching_proxy import tracing
from caching_proxy.tracing import Tracing


class FakeSpan:
    def __init__(self, name: str, kind: Any, attributes: dict[str, Any], parent: Any) -> None:
        self.name = name
        self.kind = kind
        self.attributes = dict(attributes)
        self.parent = parent
        self.exceptions: list[BaseException] = []

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def record_exception(self, exc: BaseException) -> None:
        self.exceptions.append(exc)


class FakeTracer:
    """Records spans the way an OpenTelemetry tracer would, parents included."""

    def __init__(self) -> None:
        self.spans: list[FakeSpan] = []
        self._stack: list[FakeSpan] = []

    @contextlib.contextmanager
    def start_as_current_span(
        self,
        name: str,
        context: Any = None,
        kind: Any = None,
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[FakeSpan]:
        parent = context if context is not None else (self._stack[-1] if self._stack else None)
        span = FakeSpan(name, kind, attributes or {}, parent)
        self.spans.append(span)
        self._stack.append(span)
        try:
            yield span
        finally:
            self._stack.pop()


def fake_tracing() -> tuple[Tracing, FakeTracer]:
    tracer = FakeTracer()

    def extract(carrier: Mapping[str, str]) -> Any:
        return {"remote_parent": carrier.get("traceparent")} if "traceparent" in carrier else None

    def inject(carrier: MutableMapping[str, str]) -> None:
        carrier["traceparent"] = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    return (
        Tracing(tracer, extract=extract, inject=inject, server_kind="SERVER", client_kind="CLIENT"),
        tracer,
    )


def test_disabled_tracing_is_a_no_op() -> None:
    disabled = Tracing()
    headers = [("Accept", "*/*")]

    with disabled.server_span("GET", {}, {}) as span:
        assert span is None
    with disabled.client_span("GET", {}) as span:
        assert span is None
    disabled.inject(headers)

    assert headers == [("Accept", "*/*")]
    assert disabled.enabled is False


def test_client_spans_are_children_and_inject_trace_context() -> None:
    tracing_, tracer = fake_tracing()
    headers = [("traceparent", "stale-value"), ("Accept", "*/*")]

    with (
        tracing_.server_span("GET", {"traceparent": "from-client"}, {"url.path": "/a"}),
        tracing_.client_span("GET", {"server.address": "origin"}),
    ):
        tracing_.inject(headers)

    server, client = tracer.spans
    assert server.kind == "SERVER"
    assert server.parent == {"remote_parent": "from-client"}
    assert client.kind == "CLIENT"
    assert client.parent is server
    assert headers[0] == ("Accept", "*/*")
    assert headers[1][0] == "traceparent"
    assert headers[1][1].startswith("00-")


def test_setup_without_the_extra_explains_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_otel(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("opentelemetry"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_otel)
    with pytest.raises(RuntimeError, match=r"caching-proxy\[otel\]"):
        tracing.setup_opentelemetry()


def test_close_flushes_then_shuts_down_once() -> None:
    from caching_proxy.tracing import _flush_and_shut_down

    calls: list[str] = []

    class Provider:
        def force_flush(self) -> None:
            calls.append("flush")

        def shutdown(self) -> None:
            calls.append("shutdown")

    tracing = Tracing(FakeTracer(), shutdown=_flush_and_shut_down(Provider()))
    tracing.close()
    tracing.close()

    assert calls == ["flush", "shutdown"]


def test_a_provider_without_an_sdk_has_nothing_to_flush() -> None:
    from caching_proxy.tracing import _flush_and_shut_down

    assert _flush_and_shut_down(object()) is None
    Tracing().close()  # disabled tracing closes without error
