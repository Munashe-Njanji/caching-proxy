"""Shared test configuration.

The HTTP-level tests need aiohttp and the pytest-aiohttp plugin. Pure unit
tests (cache, storage, headers, config, CLI parsing) run without them.
"""

import importlib.util

collect_ignore = (
    []
    if importlib.util.find_spec("aiohttp") and importlib.util.find_spec("pytest_aiohttp")
    else ["test_server.py", "test_client.py", "test_roadmap_spec.py"]
)
