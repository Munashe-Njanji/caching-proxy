# Common development tasks. Run `make help` to list them.

PYTHON ?= python3
PORT ?= 3000
ORIGIN ?= https://dummyjson.com
IMAGE ?= caching-proxy

.DEFAULT_GOAL := help
.PHONY: help install lint format typecheck test coverage check run client bench docker-build docker-run clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install: ## Install the package in editable mode with dev tools and git hooks
	$(PYTHON) -m pip install -e ".[dev]"
	pre-commit install

lint: ## Run ruff lint and format checks
	ruff check .
	ruff format --check .

format: ## Auto-fix lint issues and format the code
	ruff check --fix .
	ruff format .

typecheck: ## Run mypy in strict mode
	mypy caching_proxy

test: ## Run the test suite
	pytest

coverage: ## Run the tests with a coverage report
	pytest --cov --cov-report=term-missing --cov-report=html

check: lint typecheck test ## Everything CI runs

run: ## Start the proxy (override with PORT=... ORIGIN=...)
	caching-proxy --port $(PORT) --origin $(ORIGIN)

client: ## Send two rounds of requests through a running proxy
	caching-proxy-client http://localhost:$(PORT)

bench: ## Run the benchmark against a local origin and write docs/benchmarks-latest.md
	$(PYTHON) bench/benchmark.py --output docs/benchmarks-latest.md

docker-build: ## Build the Docker image
	docker build -t $(IMAGE) .

docker-run: ## Run the Docker image
	docker run --rm -p $(PORT):3000 -e CACHING_PROXY_ORIGIN=$(ORIGIN) $(IMAGE)

clean: ## Remove caches and build output
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache .coverage coverage.xml htmlcov
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
