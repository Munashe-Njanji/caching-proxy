"""Backwards-compatible entry point for the proxy server.

The implementation now lives in the ``caching_proxy`` package. These still work::

    python proxy_server.py --port 3002 --origin https://dummyjson.com
    python proxy_server.py --clear-cache

After ``pip install .`` the same options are available as ``caching-proxy``.
"""

import sys

from caching_proxy.cli import main

if __name__ == "__main__":
    sys.exit(main())
