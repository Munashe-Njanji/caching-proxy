# Contributing

Thanks for taking an interest. Bug reports, ideas and pull requests are all welcome.

## Set up

```bash
git clone https://github.com/Munashe-Njanji/caching-proxy.git
cd caching-proxy
python -m venv .venv && source .venv/bin/activate
make install   # pip install -e ".[dev]" and pre-commit install
```

## Before you open a pull request

```bash
make check     # ruff lint and format checks, mypy --strict, pytest
```

- Add or update a test for any behaviour you change. HTTP behaviour is tested end to end in
  `tests/test_server.py` against a real local origin; pure logic belongs in the matching unit
  test file.
- Keep `caching_proxy/headers.py`, `cache.py` and `storage.py` free of aiohttp imports so they
  stay easy to test.
- Update the README when you add or change an option, and add a line to `CHANGELOG.md` under
  "Unreleased".

## Commit messages

Commits follow [Conventional Commits](https://www.conventionalcommits.org/): `feat:`, `fix:`,
`perf:`, `refactor:`, `test:`, `docs:`, `build:`, `ci:` or `chore:`, with an optional scope such
as `feat(cache):`. The body explains why the change was needed.
