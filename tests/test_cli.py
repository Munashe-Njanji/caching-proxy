import os
import sys
import types
from pathlib import Path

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


def test_environment_variables_supply_defaults(
    monkeypatch: pytest.MonkeyPatch, captured_run: list[ProxyConfig]
) -> None:
    monkeypatch.setenv("CACHING_PROXY_ORIGIN", "http://origin.test")
    monkeypatch.setenv("CACHING_PROXY_PORT", "8080")
    monkeypatch.setenv("CACHING_PROXY_MAX_ENTRIES", "5")
    monkeypatch.setenv("CACHING_PROXY_IGNORE_CACHE_CONTROL", "true")

    cli.main(["--port", "9090"])

    (config,) = captured_run
    assert config.origin == "http://origin.test"
    assert config.port == 9090  # the flag wins over the environment
    assert config.max_entries == 5
    assert config.respect_cache_control is False


def test_log_level_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHING_PROXY_LOG_LEVEL", "debug")
    assert cli.build_parser().parse_args([]).log_level == "DEBUG"


def test_clear_cache_needs_neither_port_nor_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
        (["--clear-cache", "--no-persist"], "cannot be used with --no-persist"),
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
