import json
import os
import socket
import sys
import threading
import types
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from caching_proxy import __version__, cli
from caching_proxy.cache import CachedResponse
from caching_proxy.config import ProxyConfig
from caching_proxy.storage import JsonFileStore


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent of the caller's environment and logging setup."""
    for name in list(os.environ):
        if name.startswith(cli.ENV_PREFIX):
            monkeypatch.delenv(name)
    monkeypatch.setattr(cli, "configure_logging", lambda *args, **kwargs: None)


@pytest.fixture
def captured_run(monkeypatch: pytest.MonkeyPatch) -> list[ProxyConfig]:
    """Replace the server's ``run`` so ``main`` can be tested without serving."""
    calls: list[ProxyConfig] = []
    fake = types.ModuleType("caching_proxy.server")
    fake.run = calls.append  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "caching_proxy.server", fake)
    return calls


def test_serving_builds_a_config_from_flags(captured_run: list[ProxyConfig]) -> None:
    code = cli.main(
        ["--port", "3002", "--origin", "https://dummyjson.com/", "--ttl", "60", "--no-persist"]
    )

    assert code == 0
    (config,) = captured_run
    assert config.port == 3002
    assert config.origin == "https://dummyjson.com"
    assert config.ttl == 60
    assert config.cache_file is None
    assert config.respect_cache_control is True
    assert config.follow_redirects is True


def test_redirect_following_can_be_turned_off(captured_run: list[ProxyConfig]) -> None:
    cli.main(["--origin", "https://dummyjson.com", "--no-follow-redirects"])

    assert captured_run[0].follow_redirects is False


def test_redirect_hosts_flag_is_repeatable(captured_run: list[ProxyConfig]) -> None:
    cli.main(
        [
            "--origin",
            "https://dummyjson.com",
            "--allow-redirect-host",
            "cdn.example.net",
            "--allow-redirect-host",
            "auth.example.net:8443",
        ]
    )

    assert captured_run[0].redirect_hosts == ("cdn.example.net", "auth.example.net:8443")


def test_redirect_hosts_from_the_environment(
    captured_run: list[ProxyConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CACHING_PROXY_ALLOW_REDIRECT_HOSTS", "cdn.example.net, ,auth.example.net")
    cli.main(["--origin", "https://dummyjson.com"])

    assert captured_run[0].redirect_hosts == ("cdn.example.net", "auth.example.net")


def test_redirect_hosts_default_to_none(captured_run: list[ProxyConfig]) -> None:
    cli.main(["--origin", "https://dummyjson.com"])

    assert captured_run[0].redirect_hosts == ()


def test_open_admin_on_the_network_is_refused(
    captured_run: list[ProxyConfig], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--origin", "https://dummyjson.com", "--host", "0.0.0.0"])

    assert "--allow-unauthenticated-admin" in capsys.readouterr().err
    assert captured_run == []


def test_open_admin_can_be_allowed_explicitly(captured_run: list[ProxyConfig]) -> None:
    cli.main(
        [
            "--origin",
            "https://dummyjson.com",
            "--host",
            "0.0.0.0",
            "--allow-unauthenticated-admin",
        ]
    )

    assert captured_run[0].admin_exposed is True


def test_max_buffered_bytes_flag(captured_run: list[ProxyConfig]) -> None:
    cli.main(["--origin", "https://dummyjson.com", "--max-buffered-bytes", "1048576"])

    assert captured_run[0].max_buffered_bytes == 1048576


def test_shutdown_timeout_flag(captured_run: list[ProxyConfig]) -> None:
    cli.main(["--origin", "https://dummyjson.com", "--shutdown-timeout", "2.5"])

    assert captured_run[0].shutdown_timeout == 2.5


def test_stale_if_error_flag(captured_run: list[ProxyConfig]) -> None:
    cli.main(["--origin", "https://dummyjson.com", "--stale-if-error", "600"])

    assert captured_run[0].stale_if_error == 600


def test_environment_variables_supply_defaults(
    monkeypatch: pytest.MonkeyPatch, captured_run: list[ProxyConfig]
) -> None:
    monkeypatch.setenv("CACHING_PROXY_ORIGIN", "http://origin.test")
    monkeypatch.setenv("CACHING_PROXY_PORT", "8080")
    monkeypatch.setenv("CACHING_PROXY_MAX_ENTRIES", "5")
    monkeypatch.setenv("CACHING_PROXY_MAX_CACHE_BYTES", "1048576")
    monkeypatch.setenv("CACHING_PROXY_UPSTREAM_CONNECTIONS", "8")
    monkeypatch.setenv("CACHING_PROXY_IGNORE_CACHE_CONTROL", "true")

    cli.main(["--port", "9090"])

    (config,) = captured_run
    assert config.origin == "http://origin.test"
    assert config.port == 9090  # the flag wins over the environment
    assert config.max_entries == 5
    assert config.max_cache_bytes == 1048576
    assert config.upstream_connections == 8
    assert config.respect_cache_control is False


def test_otel_without_the_extra_is_a_clear_error(
    captured_run: list[ProxyConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from caching_proxy import tracing

    def missing() -> None:
        raise RuntimeError('Tracing needs the otel extra: pip install "caching-proxy[otel]"')

    monkeypatch.setattr(tracing, "setup_opentelemetry", missing)
    with pytest.raises(SystemExit):
        cli.main(["--origin", "https://dummyjson.com", "--otel"])

    assert "caching-proxy[otel]" in capsys.readouterr().err
    assert captured_run == []


def test_log_format_option(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.build_parser().parse_args(["--log-format", "json"]).log_format == "json"
    monkeypatch.setenv("CACHING_PROXY_LOG_FORMAT", "json")
    assert cli.build_parser().parse_args([]).log_format == "json"


def test_log_level_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHING_PROXY_LOG_LEVEL", "debug")
    assert cli.build_parser().parse_args([]).log_level == "DEBUG"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


class FakeProxy(BaseHTTPRequestHandler):
    """Stands in for a running caching proxy's purge endpoint."""

    requests: ClassVar[list[str]] = []
    auth: ClassVar[list[str | None]] = []

    def do_DELETE(self) -> None:
        FakeProxy.requests.append(self.path)
        FakeProxy.auth.append(self.headers.get("Authorization"))
        body = json.dumps({"removed": 3}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def running_proxy() -> Iterator[int]:
    FakeProxy.requests = []
    FakeProxy.auth = []
    server = HTTPServer(("127.0.0.1", 0), FakeProxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_purge_running_proxy(running_proxy: int) -> None:
    assert cli.purge_running_proxy("0.0.0.0", running_proxy, "__proxy/") == 3
    assert FakeProxy.requests == ["/__proxy/cache"]


def test_purge_sends_the_admin_token(running_proxy: int) -> None:
    cli.purge_running_proxy("127.0.0.1", running_proxy, "/__proxy", token="t" * 20)
    assert FakeProxy.auth == ["Bearer " + "t" * 20]


def test_clear_cache_reads_the_token_from_the_environment(
    running_proxy: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CACHING_PROXY_ADMIN_TOKEN", "e" * 20)
    cli.main(["--clear-cache", "--port", str(running_proxy), "--no-persist"])
    assert FakeProxy.auth == ["Bearer " + "e" * 20]


def test_purge_returns_none_when_nothing_is_listening() -> None:
    assert cli.purge_running_proxy("127.0.0.1", free_port(), "/__proxy") is None


def test_clear_cache_empties_a_running_proxy_and_the_file(
    running_proxy: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "cache.json"
    JsonFileStore(path).save({"/a": CachedResponse(200, (), b"x", stored_at=0, expires_at=1e12)})

    code = cli.main(["--clear-cache", "--port", str(running_proxy), "--cache-file", str(path)])

    out = capsys.readouterr().out
    assert code == 0
    assert f"Cleared 3 cached response(s) from the proxy on port {running_proxy}" in out
    assert "Cleared 1 cached response(s) from" in out
    assert JsonFileStore(path).load() == {}


def test_clear_cache_needs_neither_port_nor_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "purge_running_proxy", lambda *args, **kwargs: None)
    path = tmp_path / "cache.json"
    entry = CachedResponse(200, (), b"x", stored_at=0, expires_at=1e12)
    JsonFileStore(path).save({"/a": entry, "/b": entry})

    assert cli.main(["--clear-cache", "--cache-file", str(path)]) == 0

    assert "Cleared 2 cached response(s)" in capsys.readouterr().out
    assert JsonFileStore(path).load() == {}


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "--origin is required"),
        (["--origin", "dummyjson.com"], "absolute http(s) URL"),
        (["--origin", "https://x.test", "--port", "0"], "port must be between"),
        (["--clear-cache", "--no-persist", "--port", "1"], "no caching proxy answered"),
        (["--origin", "https://x.test", "--log-level", "loud"], "invalid choice"),
    ],
)
def test_bad_arguments_exit_with_a_clear_message(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)

    assert excinfo.value.code == 2
    assert message in capsys.readouterr().err


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])

    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out
