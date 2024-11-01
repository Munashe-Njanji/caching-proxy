"""Backwards-compatible entry point for the demo client.

The implementation now lives in ``caching_proxy.client``. These still work::

    python proxy_client.py                       # asks for the proxy URL
    python proxy_client.py http://localhost:3002 /products /users

After ``pip install .`` the same options are available as ``caching-proxy-client``.
"""

import sys

from caching_proxy.client import main

if __name__ == "__main__":
    sys.exit(main())
