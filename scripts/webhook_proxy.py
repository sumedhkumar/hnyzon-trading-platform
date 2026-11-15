"""Tiny path-filtering proxy: forwards ONLY POST /api/v1/webhooks/<id> to the local Hnyzon API.

Point the public tunnel at this proxy (default 127.0.0.1:8100), never at the app itself. With HNYZON_AUTH_MODE=none the
app treats every caller as the owner, so everything except the TradingView webhook must stay unreachable from the internet.

    uv run python scripts/webhook_proxy.py [--port 8100] [--upstream http://127.0.0.1:8000]
"""

from __future__ import annotations

import argparse
import re

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response

ALLOWED = re.compile(r"^/api/v1/webhooks/[A-Za-z0-9_\-]{8,200}$")
FORWARD_HEADERS = {"content-type", "x-hnyzon-token", "user-agent"}


def build_app(upstream: str) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    client = httpx.AsyncClient(base_url=upstream, timeout=30.0)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def proxy(path: str, request: Request) -> Response:
        full = "/" + path
        if request.method != "POST" or not ALLOWED.match(full):
            return Response(status_code=404)
        body = await request.body()
        if len(body) > 65536:
            return Response(status_code=413)
        headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_HEADERS}
        resp = await client.post(full, content=body, params=dict(request.query_params), headers=headers)
        return Response(content=resp.content, status_code=resp.status_code, media_type=resp.headers.get("content-type"))

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--upstream", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    uvicorn.run(build_app(args.upstream), host="127.0.0.1", port=args.port, log_level="warning")
