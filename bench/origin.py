"""A controllable origin server for benchmarks.

GET /payload?size=BYTES&id=ANYTHING answers after --latency seconds with a
body of the given size and Cache-Control: max-age=300. GET /__count returns
how many payload requests it has served; POST /__reset zeroes the count.
"""

from __future__ import annotations

import argparse
import asyncio

from aiohttp import web


def build_app(latency: float) -> web.Application:
    served = {"count": 0}
    bodies: dict[int, bytes] = {}

    async def payload(request: web.Request) -> web.Response:
        served["count"] += 1
        await asyncio.sleep(latency)
        size = int(request.query.get("size", "1024"))
        body = bodies.get(size)
        if body is None:
            # Built once per size. (setdefault would rebuild the body on every
            # request, making the origin CPU-bound on large bodies.)
            body = bodies[size] = bytes(range(251)) * (size // 251) + bytes(range(size % 251))
        return web.Response(
            body=body,
            content_type="application/octet-stream",
            headers={"Cache-Control": "max-age=300"},
        )

    async def count(request: web.Request) -> web.Response:
        return web.json_response(served)

    async def reset(request: web.Request) -> web.Response:
        served["count"] = 0
        return web.json_response(served)

    app = web.Application()
    app.router.add_get("/payload", payload)
    app.router.add_get("/__count", count)
    app.router.add_post("/__reset", reset)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--latency", type=float, default=0.05)
    args = parser.parse_args()
    web.run_app(
        build_app(args.latency), host="127.0.0.1", port=args.port, print=None, access_log=None
    )


if __name__ == "__main__":
    main()
