# syntax=docker/dockerfile:1

# ---- build: turn the project and its dependencies into wheels ----
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY caching_proxy ./caching_proxy
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

# ---- runtime: a small image with no compilers and a non-root user ----
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CACHING_PROXY_HOST=0.0.0.0 \
    CACHING_PROXY_PORT=3000 \
    CACHING_PROXY_CACHE_FILE=/data/cache.json

RUN useradd --create-home --uid 10001 proxy \
    && mkdir /data \
    && chown proxy /data

COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

USER proxy
VOLUME ["/data"]
EXPOSE 3000

# Reads the same CACHING_PROXY_PORT and CACHING_PROXY_ADMIN_PREFIX the proxy
# uses, so changing either does not make a healthy container look unhealthy.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; e = os.environ.get; urllib.request.urlopen('http://127.0.0.1:%s/%s/health' % (e('CACHING_PROXY_PORT', '3000'), e('CACHING_PROXY_ADMIN_PREFIX', '/__proxy').strip('/')), timeout=2)"]

ENTRYPOINT ["caching-proxy"]
