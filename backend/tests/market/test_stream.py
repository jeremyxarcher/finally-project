"""SSE stream: router factory, generator behaviour, and an end-to-end HTTP check."""

import asyncio
import json

import pytest
from fastapi import FastAPI

from app.market import PriceCache, create_stream_router
from app.market.stream import SSE_HEADERS, _generate_events, format_prices_event


class FakeRequest:
    client = None

    def __init__(self):
        self.disconnected = False

    async def is_disconnected(self):
        return self.disconnected


def parse(event: str) -> dict:
    assert event.startswith("data: ") and event.endswith("\n\n")
    return json.loads(event[6:])


def test_router_factory_has_no_shared_state():
    c = PriceCache()
    r1, r2 = create_stream_router(c), create_stream_router(c)
    assert r1 is not r2
    assert [r.path for r in r1.routes] == ["/api/stream/prices"]
    assert len(r2.routes) == 1


def test_format_prices_event_shape():
    c = PriceCache()
    c.update("AAPL", 190.05, timestamp=1.0)
    c.update("AAPL", 190.12, timestamp=2.0)
    c.update("MSFT", 420.0, timestamp=2.0)
    data = parse(format_prices_event(c))
    assert set(data) == {"AAPL", "MSFT"}
    assert data["AAPL"] == {
        "ticker": "AAPL",
        "price": 190.12,
        "previous_price": 190.05,
        "timestamp": 2.0,
        "change": 0.07,
        "change_percent": 0.0368,
        "direction": "up",
    }
    assert "\n" not in format_prices_event(c)[:-2]  # one data: line


async def test_generator_sends_retry_state_and_empty_map():
    c = PriceCache()
    c.update("AAPL", 190.0)
    req = FakeRequest()
    gen = _generate_events(c, req, interval=0.01)
    assert await gen.__anext__() == "retry: 1000\n\n"
    assert parse(await gen.__anext__())["AAPL"]["price"] == 190.0
    c.remove("AAPL")
    assert parse(await gen.__anext__()) == {}
    req.disconnected = True
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()


async def test_generator_pushes_on_version_change_only():
    c = PriceCache()
    c.update("AAPL", 1.0)
    gen = _generate_events(c, FakeRequest(), interval=0.01, heartbeat=10)
    await gen.__anext__()  # retry
    await gen.__anext__()  # initial state
    nxt = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.05)
    assert not nxt.done()  # nothing changed -> nothing sent
    c.update("AAPL", 2.0)
    assert parse(await asyncio.wait_for(nxt, 1))["AAPL"]["direction"] == "up"
    await gen.aclose()


async def test_generator_heartbeat_when_idle():
    c = PriceCache()
    c.update("AAPL", 1.0)
    gen = _generate_events(c, FakeRequest(), interval=0.01, heartbeat=0.03)
    await gen.__anext__()  # retry
    await gen.__anext__()  # state
    assert await gen.__anext__() == ": ping\n\n"
    await gen.aclose()


async def test_generator_reraises_cancellation():
    c = PriceCache()
    gen = _generate_events(c, FakeRequest(), interval=0.01)

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_http_endpoint_streams_prices():
    """Real ASGI request through FastAPI: headers, media type and the first payload."""
    c = PriceCache()
    c.update("AAPL", 190.0)
    app = FastAPI()
    app.include_router(create_stream_router(c, interval=0.01))

    messages: list[dict] = []
    body = b""
    sent_request = False

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(0.2)
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal body
        messages.append(message)
        if message["type"] == "http.response.body":
            body += message.get("body", b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "path": "/api/stream/prices",
        "raw_path": b"/api/stream/prices",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "scheme": "http",
        "root_path": "",
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=5)

    start = messages[0]
    assert start["status"] == 200
    headers = {k.decode(): v.decode() for k, v in start["headers"]}
    assert headers["content-type"].startswith("text/event-stream")
    for k, v in SSE_HEADERS.items():
        assert headers[k.lower()] == v
    text = body.decode()
    assert text.startswith("retry: 1000\n\n")
    first = text.split("\n\n")[1]
    assert json.loads(first[len("data: ") :])["AAPL"]["price"] == 190.0
