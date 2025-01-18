import doctest

import pytest

from caching_proxy import redaction
from caching_proxy.redaction import redact_target


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/products", "/products"),
        ("/products?", "/products?"),
        ("/reset?token=abc123", "/reset?token=*"),
        ("/search?q=shoes&page=2", "/search?q=*&page=*"),
        ("/flags?debug&verbose=1", "/flags?debug&verbose=*"),
        ("/weird?a=b=c", "/weird?a=*"),
    ],
)
def test_redact_target(target: str, expected: str) -> None:
    assert redact_target(target) == expected


def test_docstring_examples() -> None:
    assert doctest.testmod(redaction).failed == 0
