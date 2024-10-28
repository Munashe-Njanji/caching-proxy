"""Allow ``python -m caching_proxy``."""

import sys

from caching_proxy.cli import main

if __name__ == "__main__":
    sys.exit(main())
