"""SSE endpoint: GET /api/stream/prices."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from .cache import PriceCache

logger = logging.getLogger(__name__)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",  # disable proxy buffering (nginx, App Runner)
}


def create_stream_router(
    price_cache: PriceCache, interval: float = 0.5, heartbeat: float = 15.0
) -> APIRouter:
    """Build a fresh router per call (no module-level state; REVIEW.md C1)."""
    router = APIRouter(prefix="/api/stream", tags=["streaming"])

    @router.get("/prices")
    async def stream_prices(request: Request) -> StreamingResponse:
        return StreamingResponse(
            _generate_events(price_cache, request, interval, heartbeat),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )

    return router


def format_prices_event(price_cache: PriceCache) -> str:
    """One SSE message: a JSON map of every cached (= tracked) ticker."""
    data = {t: u.to_dict() for t, u in price_cache.get_all().items()}
    return f"data: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _generate_events(
    price_cache: PriceCache,
    request: Request,
    interval: float = 0.5,
    heartbeat: float = 15.0,
) -> AsyncGenerator[str, None]:
    yield "retry: 1000\n\n"  # EventSource reconnect delay
    client = request.client.host if request.client else "unknown"
    logger.info("SSE client connected: %s", client)
    last_version = -1  # forces an immediate first message with the current state
    last_sent = time.monotonic()
    try:
        while not await request.is_disconnected():
            version = price_cache.version
            if version != last_version:
                last_version = version
                yield format_prices_event(price_cache)  # sent even if {} (last ticker removed)
                last_sent = time.monotonic()
            elif time.monotonic() - last_sent >= heartbeat:
                # Comment line: keeps idle connections open through proxies,
                # but does NOT fire onmessage, so the stale (yellow) dot still works.
                yield ": ping\n\n"
                last_sent = time.monotonic()
            await asyncio.sleep(interval)
        logger.info("SSE client disconnected: %s", client)
    except asyncio.CancelledError:
        logger.info("SSE stream cancelled: %s", client)
        raise  # REVIEW.md C5: never swallow cancellation
